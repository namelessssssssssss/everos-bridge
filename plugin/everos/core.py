"""EverOS 接线核心（纯标准库）：配置、读写 API、召回格式化、会话记录解析、补 flush、本地记忆同步。

被 hook.py（Claude Code / Codex 生命周期 hook）和 mcp_server.py（任意 MCP 客户端）共用。

配置优先级：环境变量 > $EVEROS_HOME/config.env（EVEROS_HOME 默认 ~/.everos）。
  EVEROS_API_KEY        必填；云端会话可改用网络密钥（代理注入 Authorization，脚本不带 key）
  EVEROS_USER_ID        记忆空间（必填，没有默认值，避免写错空间）
  EVEROS_API_BASE       默认 https://api.evermind.ai（兼容旧名 EVEROS_BASE_URL）
  EVEROS_OWNER_ALIASES  botmux <sender> 邮箱前缀命中即视为 owner，逗号分隔
  EVEROS_INJECT=0       关闭读侧注入；EVEROS_WRITE=0 关闭写侧（等价于 EVEROS_WRITE_MODE=off）
  EVEROS_PRACTICE_REMINDER=0 关闭本机 Stop 漏写做法提醒（默认开启；仅在多步工具调用且出现失败/重试时触发）
  EVEROS_WRITE_MODE     写侧模式：eco（默认省额度）| full | curated | off
  EVEROS_DAILY_WRITE_BUDGET 每日自动采集软预算（CST 自然日自动 add 批次数，默认 120；0 关闭上限），超限自动降级 curated
  EVEROS_ECO_ASSISTANT_CHARS eco 模式单条助手回复保留字数上限（首尾保留，默认 1200）
  EVEROS_ECO_USER_CHARS      eco 模式单条用户消息保留字数上限（默认 4000）
  EVEROS_API_VERSION    v2（默认）或 v1；v1 即将退役，只为回退保留
  EVEROS_READ_V1=1      过渡期：读取时同时查 v1 旧库并合并（官方迁完数据后关掉）
  EVEROS_AGENT_ID       v2 里助手消息的归属 agent，默认 <user_id>_agent；原 agent 名记在 sender_name
  EVEROS_MIN_SCORE      v2 检索的得分门槛，默认 0.3
  EVEROS_RECALL_TIMEOUT 旧版画像读取预算（秒）；不再控制提问检索
  EVEROS_AGENTIC_TIMEOUT 自动/手动深检索（agentic 与 context）的总预算（秒），默认 180，包含回退
  EVEROS_PROMPT_CONTEXT  提示词 hook 是否自动启用 context 检索（1/0 或 true/false，默认 1；0 退回 agentic）
  EVEROS_PROMPT_METHOD   提示词 hook 每轮默认检索方式（context | agentic | hybrid，默认 context；兼容旧名 EVEROS_PROMPT_FIRST_METHOD）
  EVEROS_RECALL_CHARS   每轮注入上限（字），默认 2000
  EVEROS_PROFILE_CHARS  SessionStart 自动注入画像的上限（字，按整行截断），默认 2500
  EVEROS_PROFILE_EXCLUDE_CATEGORIES SessionStart 自动注入时过滤的画像分类（逗号分隔），默认 兴趣爱好,hobbies,interests；设 none 关闭过滤
  EVEROS_PROFILE_INCLUDE_TRAITS SessionStart 自动注入是否包含 implicit_traits（默认 0 省略，设 1 开启；memory_profile 查看始终保留全部原始条目）
  EVEROS_CASE_WAIT      写做法后等待 v2 生成做法 case 的上限（秒），默认 30；0 关闭回读
"""
from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import math
import os
import queue
import re
import shlex
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import trae
import quota
from config_env import env_values

CST = timezone(timedelta(hours=8))
MAX_MSG_CHARS = 20000          # full 模式及结构化记录：只截断超长粘贴
ECO_ASSISTANT_CHARS = 1200     # eco 模式：自动采集单条助手回复首尾保留上限
ECO_USER_CHARS = 4000          # eco 模式：自动采集单条用户原话保留上限
PROFILE_CHARS = 2500           # SessionStart 自动注入画像默认上限（按整行截断）
PROFILE_EXCLUDE_CATEGORIES = ("兴趣爱好", "hobbies", "interests")
WAKEUP_FLUSH_MS = 15 * 60_000  # eco 模式：后台唤醒续写静置超过 15 分钟后由 sweep 落盘
REMEMBER_DEDUPE_MS = 10 * 60_000  # eco 模式：同轮 memory_remember 后的自动采集去重窗口
MAX_BODY_BYTES = 250_000       # 单次 add 请求体上限（留余量）
WRITE_MODES = {
    "full": {"writable": True, "auto_capture": True, "compact": False,
             "coalesce_wakeup": False, "dedupe_remember": False, "daily_budget": True},
    "eco": {"writable": True, "auto_capture": True, "compact": True,
            "coalesce_wakeup": True, "dedupe_remember": True, "daily_budget": True},
    "curated": {"writable": True, "auto_capture": False, "compact": False,
                "coalesce_wakeup": False, "dedupe_remember": False, "daily_budget": False},
    "off": {"writable": False, "auto_capture": False, "compact": False,
            "coalesce_wakeup": False, "dedupe_remember": False, "daily_budget": False},
}
IDLE_FLUSH_H = 2
SWEEP_EVERY_MIN = 30
READ_TIMEOUT = 6               # 读侧同步注入的网络超时，宁可不注入也不拖慢会话
AGENTIC_TIMEOUT = 180          # 自动/手动深检索的默认共同预算，包含回退
FALLBACK_TIMEOUT = 30          # 为正常但较慢的 hybrid 请求保留恢复窗口
AGENT_MIN_SCORE = 0.55         # 「做法」类召回的相关度门槛
PRACTICE_MIN_STEPS = 3         # v2 少于 3 轮工具调用不提炼做法 case
CASE_WAIT = 30                 # 写做法后等待 v2 做法 case 的默认上限（秒）
CASE_WAIT_MAX = 150            # 留在 Codex / MiMo 默认 190 秒外层超时之内
CASE_POLL = 3
# 步骤结果标记：(工具结果前缀, 复盘句开头)。v2 只提炼有试错、意外或用户纠正的轨迹。
PRACTICE_OUTCOMES = {"ok": None, "failed": ("失败", "这一步没走通"),
                     "unexpected": ("意外", "这一步的结果出乎意料")}
PRACTICE_STEPS_HINT = ("做法轨迹至少需要 3 个真实步骤：EverOS v2 少于 3 轮工具调用不会提炼做法 case。"
                       "只有一两步的结论改用 memory_remember；不要补写没有发生的步骤。")
RECALL_WORDS = ("上次", "之前", "以前", "我说过", "记得", "按我习惯", "老规矩", "last time",
                "remember", "previously", "as before")

_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_INJECTED_MEMORY = re.compile(
    r"^\s*(?:<(?:everos_memory|system-reminder)>.*?</(?:everos_memory|system-reminder)>\s*)+",
    re.S,
)
# Kimi Work 桌面端给每条用户提问加的前导脚手架（不是用户原话）
_DESKTOP_META = re.compile(r"^<meta\b[^>]*?/?>\s*", re.S)
_EXTERNAL_CODEX_PAGE = re.compile(
    r"^\s*(?:<external_codex_apps_[^>]+>.*?</external_codex_apps_[^>]+>\s*)+",
    re.S,
)
_FENCED_CODE_RE = re.compile(r"(```[^\n]*\n.*?\n```|~~~[^\n]*\n.*?\n~~~)", re.S)
_FILE_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(file://[^)\s]+\)")
_SKIP_PREFIX = ("<local-command-", "<task-notification>", "[SYSTEM NOTIFICATION",
                "<heartbeat>", "<external_codex_apps_",
                "Caveat: The messages below",
                "This is an app-generated request for a suggested next user message.",
                "# Overview\n\nGenerate 0 to 3 hyperpersonalized suggestions")
# Codex 以 role=user 注入的脚手架（环境、AGENTS.md、插件推荐、IDE Companion 页面、定时心跳等），不是用户原话
_CODEX_SCAFFOLD = ("<environment_context>", "<user_instructions>", "<recommended_plugins>",
                   "<app-context>", "<codex_internal_context", "<companion", "<ide_",
                   "<current_open_file", "<open_files", "<attached_files",
                   "<skills_instructions>", "<plugins_instructions>", "<permissions",
                   "<collaboration_mode>", "<multi_agent_mode>", "<subagent_notification>",
                   "<system-reminder>", "<everos_memory>", "<heartbeat>", "<external_codex_apps_",
                   "# AGENTS.md", "# Context from my IDE setup:", "# Environment", "<INSTRUCTIONS>",
                   "<user_shell_command>", "<turn_aborted>", "<skill>")


def is_heartbeat_text(text: object) -> bool:
    """识别宿主定时任务注入的 <heartbeat> 自动轮次（非真人提问）。"""
    if not isinstance(text, str):
        return False
    cleaned = _REMINDER.sub("", strip_injected_memory(text)).lstrip()
    return cleaned.startswith("<heartbeat>")


def strip_injected_memory(text: str) -> str:
    """剥离宿主在用户消息开头拼入的 <everos_memory> / <system-reminder> 注入块。"""
    return _INJECTED_MEMORY.sub("", str(text or ""))


def _home() -> Path:
    if os.environ.get("EVEROS_HOME"):
        return Path(os.environ["EVEROS_HOME"]).expanduser()
    return Path.home() / ".everos"


HOME = _home()
STATE = HOME / "state"
SESS_DIR = STATE / "sessions"
RECALL_DIR = STATE / "recall"
LOG = STATE / "hook.log"
SWEEP_MARK = STATE / "last_sweep"
LOCALMEM_ROOT = Path.home() / ".claude" / "projects"
LOCALMEM_LEDGER = STATE / "localmem.json"


# ---------- 基础 ----------

def log(msg: str) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with open(LOG.with_suffix(".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if LOG.exists() and LOG.stat().st_size > 1_000_000:
                try:
                    LOG.replace(LOG.with_suffix(".log.1"))
                except OSError:
                    # Windows readers can deny rename/delete sharing. Keep the
                    # current event and retry rotation on a later append.
                    pass
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now(CST):%Y-%m-%d %H:%M:%S} {msg}\n")
    except Exception:
        pass


def log_error(label: str, error: Exception) -> None:
    """Keep real/partial failures visible; cached-only refusals are already known."""
    if not quota.is_cached_refusal(error):
        log(f"{label}: {error!r}")


def cfg() -> dict:
    out = {}
    path = HOME / "config.env"
    if path.is_file():
        out = env_values(path.read_text(encoding="utf-8"))
    for k in ("EVEROS_API_KEY", "EVEROS_USER_ID", "EVEROS_API_BASE", "EVEROS_BASE_URL",
              "EVEROS_OWNER_ALIASES", "EVEROS_INJECT", "EVEROS_WRITE", "EVEROS_WRITE_MODE",
              "EVEROS_PRACTICE_REMINDER",
              "EVEROS_DAILY_WRITE_BUDGET", "EVEROS_ECO_ASSISTANT_CHARS", "EVEROS_ECO_USER_CHARS",
              "EVEROS_API_VERSION", "EVEROS_READ_V1", "EVEROS_AGENT_ID", "EVEROS_MIN_SCORE",
              "EVEROS_RECALL_TIMEOUT", "EVEROS_RECALL_CHARS", "EVEROS_AGENTIC_TIMEOUT",
              "EVEROS_PROMPT_CONTEXT", "EVEROS_PROMPT_METHOD", "EVEROS_PROMPT_FIRST_METHOD",
              "EVEROS_PROFILE_CHARS", "EVEROS_PROFILE_EXCLUDE_CATEGORIES", "EVEROS_PROFILE_INCLUDE_TRAITS",
              "EVEROS_CASE_WAIT"):
        if k == "EVEROS_PROFILE_EXCLUDE_CATEGORIES" and k in os.environ:
            out[k] = os.environ[k]
        elif os.environ.get(k):
            out[k] = os.environ[k]
    out.setdefault("EVEROS_API_BASE", out.get("EVEROS_BASE_URL", "https://api.evermind.ai"))
    return out


def owner() -> str:
    uid = cfg().get("EVEROS_USER_ID")
    if not uid:
        raise RuntimeError("EVEROS_USER_ID 未配置")
    return uid


def version() -> str:
    return "v1" if cfg().get("EVEROS_API_VERSION", "v2").lower() == "v1" else "v2"


def read_v1() -> bool:
    return version() == "v1" or cfg().get("EVEROS_READ_V1") == "1"


def agent_id() -> str:
    return cfg().get("EVEROS_AGENT_ID") or f"{owner()}_agent"


def _num(key: str, default: float) -> float:
    try:
        return float(cfg().get(key, default))
    except ValueError:
        return default


def agentic_timeout(config: dict | None = None) -> float:
    """Validate the shared automatic/manual deep-search budget."""
    value = (cfg() if config is None else config).get("EVEROS_AGENTIC_TIMEOUT", AGENTIC_TIMEOUT)
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("EVEROS_AGENTIC_TIMEOUT 须为正有限秒数") from None
    if isinstance(value, bool) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("EVEROS_AGENTIC_TIMEOUT 须为正有限秒数")
    return seconds


def _parse_prompt_context(config: dict, *, strict: bool = False) -> bool:
    raw = config.get("EVEROS_PROMPT_CONTEXT")
    if isinstance(raw, bool):
        return raw
    text = str(raw or "").strip().lower()
    if text in ("", "1", "true", "on", "yes"):
        return True
    if text in ("0", "false", "off", "no"):
        return False
    if strict:
        raise ValueError("EVEROS_PROMPT_CONTEXT 须为 1/0 或 true/false")
    return True


def _parse_prompt_method_value(config: dict, key: str, *, strict: bool = False) -> str | None:
    raw = config.get(key)
    if isinstance(raw, bool):
        if strict:
            raise ValueError(f"{key} 须为 context、agentic 或 hybrid")
        return None
    text = str(raw or "").strip().lower()
    if not text:
        return None
    if text in ("context", "agentic", "hybrid"):
        return text
    if strict:
        raise ValueError(f"{key} 须为 context、agentic 或 hybrid")
    return None


def _parse_prompt_first_method(config: dict, *, strict: bool = False) -> str:
    value = _parse_prompt_method_value(config, "EVEROS_PROMPT_FIRST_METHOD", strict=strict)
    return value or "context"


def _parse_prompt_method(config: dict, *, strict: bool = False) -> str:
    explicit = _parse_prompt_method_value(config, "EVEROS_PROMPT_METHOD", strict=strict)
    legacy = _parse_prompt_method_value(config, "EVEROS_PROMPT_FIRST_METHOD", strict=strict)
    return explicit or legacy or "context"


def prompt_method(config: dict | None = None, *, strict: bool = False) -> str:
    """解析提示词 hook 每轮的检索方式：默认 context，可由配置覆盖或降为 agentic。"""
    c = cfg() if config is None else config
    ctx_enabled = _parse_prompt_context(c, strict=strict)
    method = _parse_prompt_method(c, strict=strict)
    return method if ctx_enabled else "agentic"


def prompt_first_method(config: dict | None = None, *, strict: bool = False) -> str:
    """兼容旧名：与 prompt_method 一致，返回当前提示词 hook 默认检索方式。"""
    return prompt_method(config, strict=strict)


def case_wait() -> float:
    """写做法后的回读上限；配置非法时退回默认值，不因此让写入失败。"""
    value = cfg().get("EVEROS_CASE_WAIT", CASE_WAIT)
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(CASE_WAIT)
    if not math.isfinite(seconds) or seconds < 0:
        return float(CASE_WAIT)
    return min(seconds, float(CASE_WAIT_MAX))


def network_secret_mode() -> bool:
    """云端会话且没给 key：认为已配置网络密钥，由代理在出站时注入 Authorization。"""
    return os.environ.get("CLAUDE_CODE_REMOTE") == "true" and not cfg().get("EVEROS_API_KEY")


def ready() -> bool:
    c = cfg()
    return bool(c.get("EVEROS_USER_ID")) and (bool(c.get("EVEROS_API_KEY")) or network_secret_mode())


def write_mode(config: dict | None = None, *, strict: bool = False) -> str:
    """解析写侧模式：EVEROS_WRITE=0 优先等价于 off；默认 eco。"""
    c = cfg() if config is None else config
    if str(c.get("EVEROS_WRITE", "")).strip() == "0":
        return "off"
    raw = str(c.get("EVEROS_WRITE_MODE") or "").strip().lower()
    if not raw:
        return "eco"
    if raw in WRITE_MODES:
        return raw
    if strict:
        raise ValueError("EVEROS_WRITE_MODE 须为 full、eco、curated 或 off")
    return "eco"


def write_policy(config: dict | None = None) -> dict:
    return WRITE_MODES[write_mode(config)]


def practice_reminder_enabled(config: dict | None = None) -> bool:
    """本机 Stop 漏写做法提醒开关：读侧注入与写侧开启且 EVEROS_PRACTICE_REMINDER 未关闭时启用。"""
    c = cfg() if config is None else config
    if str(c.get("EVEROS_INJECT", "")).strip() == "0" or write_mode(c) == "off":
        return False
    raw = str(c.get("EVEROS_PRACTICE_REMINDER", "")).strip().lower()
    return raw not in ("0", "false", "off", "no")


def auto_capture_enabled(config: dict | None = None) -> bool:
    return bool(write_policy(config)["auto_capture"])


def ensure_writable() -> None:
    """所有写入口共用开关，包括 MCP 与手工维护命令。"""
    c = cfg()
    if str(c.get("EVEROS_WRITE", "")).strip() == "0":
        raise RuntimeError("EverOS 写入已关闭（EVEROS_WRITE=0）")
    if write_mode(c) == "off":
        raise RuntimeError("EverOS 写入已关闭（EVEROS_WRITE_MODE=off）")


def _bounded_chars(key: str, default: int, minimum: int) -> int:
    val = int(_num(key, default))
    return max(minimum, min(val, MAX_MSG_CHARS))


def eco_assistant_chars() -> int:
    return _bounded_chars("EVEROS_ECO_ASSISTANT_CHARS", ECO_ASSISTANT_CHARS, 200)


def eco_user_chars() -> int:
    return _bounded_chars("EVEROS_ECO_USER_CHARS", ECO_USER_CHARS, 500)


def _clip_head_tail(text: str, limit: int, label: str = "eco 省略中间细节") -> str:
    text = str(text).strip()
    if len(text) <= limit:
        return text
    head_len = max(120, int(limit * 0.65))
    tail_len = max(80, limit - head_len)
    if head_len + tail_len >= len(text):
        return text
    return (text[:head_len].rstrip()
            + f"\n…[{label}，原文共 {len(text)} 字]…\n"
            + text[-tail_len:].lstrip())


def _compact_markdown_tables(text: str, max_rows: int = 4) -> str:
    lines = text.splitlines()
    out: list[str] = []
    table_buf: list[str] = []

    def flush_table():
        nonlocal table_buf
        if not table_buf:
            return
        is_md_table = (len(table_buf) >= 2 and "|" in table_buf[0]
                       and re.search(r"^\s*\|?[\s:-]+\|", table_buf[1]))
        if is_md_table and len(table_buf) > max_rows + 1:
            out.extend(table_buf[:max_rows])
            out.append(f"| … | [eco 省略表格其余 {len(table_buf) - max_rows} 行] |")
        else:
            out.extend(table_buf)
        table_buf = []

    for line in lines:
        if line.lstrip().startswith("|"):
            table_buf.append(line)
        else:
            flush_table()
            out.append(line)
    flush_table()
    return "\n".join(out)


def compact_eco_text(text: str, role: str, *, limit: int | None = None) -> str:
    """eco 模式对话原文脱水：保留用户原话与助手首尾结论，折叠大代码块、长表格与本地 file:// 链接。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    if role == "user":
        cap = eco_user_chars() if limit is None else limit

        def _shrink_user_code(match: re.Match) -> str:
            block = match.group(0)
            if len(block) < 800:
                return block
            return _clip_head_tail(block, 320, "eco 折叠粘贴代码块")

        cleaned = _FENCED_CODE_RE.sub(_shrink_user_code, raw)
        return _clip_head_tail(cleaned, cap)

    cap = eco_assistant_chars() if limit is None else limit

    def _shrink_assistant_code(match: re.Match) -> str:
        block = match.group(0)
        if len(block) < 120 and block.count("\n") <= 2:
            return block
        return "[代码已省略]"

    cleaned = _FENCED_CODE_RE.sub(_shrink_assistant_code, raw)
    cleaned = _FILE_LINK_RE.sub(r"\1", cleaned)
    cleaned = _compact_markdown_tables(cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return _clip_head_tail(cleaned, cap)


def compact_eco_messages(msgs: list[dict]) -> list[dict]:
    out = []
    for m in msgs:
        compacted = compact_eco_text(m.get("content", ""), m.get("role", "assistant"))
        if compacted:
            out.append({**m, "content": compacted})
    return out


def allow_auto_write(policy: dict | None = None) -> bool:
    """检查自动背景采集是否允许执行（含 curated 模式与每日软预算自动降级）。"""
    pol = write_policy() if policy is None else policy
    if not pol["auto_capture"]:
        return False
    if not pol["daily_budget"] or not ready():
        return True
    budget = quota.DailyBudget(STATE, cfg())
    allowed, newly_downgraded = budget.allow_auto()
    if newly_downgraded:
        log(json.dumps({"event": "write_budget_downgraded", "day": budget.today(),
                        "budget": budget.limit, "fallback_mode": "curated"}, separators=(",", ":")))
    return allowed


def record_auto_write(batches: int, msgs: list[dict]) -> None:
    if batches <= 0 or not ready():
        return
    try:
        quota.DailyBudget(STATE, cfg()).record_auto(
            batches, len(msgs), sum(len(str(m.get("content", ""))) for m in msgs))
    except OSError:
        pass


def record_curated_write(writes: int = 1) -> None:
    if writes <= 0 or not ready():
        return
    try:
        quota.DailyBudget(STATE, cfg()).record_curated(writes)
    except OSError:
        pass


class APIResponseError(RuntimeError):
    """服务端返回业务失败或未完成；与可重试的网络异常区分。"""


def _check_response(out: dict) -> dict:
    if not isinstance(out, dict):
        raise APIResponseError("EverOS 返回了无效响应对象")
    code = out.get("code")
    if (code is not None and code not in (0, 200, "0", "200")) or out.get("success") is False or out.get("error"):
        detail = str(out.get("message") or out.get("error") or "业务请求失败")[:200]
        raise APIResponseError(f"EverOS 请求失败（code={code!r}）：{detail}")
    if str(out.get("status", "")).lower() in ("error", "failed", "failure"):
        raise APIResponseError("EverOS 请求失败：" + str(out.get("message") or out["status"])[:200])
    return out


def api(path: str, body: dict, timeout: float = 90) -> dict:
    c = cfg()
    headers = {"Content-Type": "application/json"}
    if c.get("EVEROS_API_KEY"):
        headers["Authorization"] = f"Bearer {c['EVEROS_API_KEY']}"
    elif not network_secret_mode():
        raise RuntimeError("EVEROS_API_KEY 未配置")
    req = urllib.request.Request(c["EVEROS_API_BASE"].rstrip("/") + path,
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 method="POST", headers=headers)
    gate = quota.Gate.for_path(STATE, c, path)
    probe = gate.before(timeout) if gate else None
    success = False
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            info, error = quota.inspect_error(exc)
            if info:
                blocked = quota.Gate(STATE, c, info["resource"])
                refusal, changed = blocked.block(info["balance"], error.headers)
                error.close()
                if changed:
                    log(json.dumps({"event": "quota_paused", "quota_type": info["resource"],
                                    "balance": info["balance"]}, separators=(",", ":")))
                raise refusal from None
            raise error
        out = _check_response(json.loads(raw) if raw else {})
        success = True
        return out
    finally:
        if gate:
            gate.finish(probe, success)


def ts_ms(iso: str | None) -> int:
    if not iso:
        return int(time.time() * 1000)
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def epoch_ms(value) -> int:
    """接口时间戳统一成毫秒：兼容秒/毫秒数字和 ISO 字符串；无时区按 UTC，解析失败返回 0。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return 0
        return int(round(value if value > 1e11 else value * 1000))
    text = str(value or "").strip()
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return epoch_ms(float(text))
    text = re.sub(r"(\.\d{1,6})\d*", lambda m: m.group(1).ljust(7, "0"), text.replace("Z", "+00:00"), count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def clip(text: str, limit: int = MAX_MSG_CHARS) -> str:
    text = str(text).strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[已截断，原文共 {len(text)} 字]"


def load_state(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(p: Path, st: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def slug(text: str, limit: int = 40) -> str:
    return re.sub(r"[^\w一-鿿]+", "_", text).strip("_")[:limit]


# ---------- 读：画像与召回（v2 为主，过渡期合并 v1） ----------

def _profile_excluded_categories(config: dict | None = None) -> set[str]:
    c = cfg() if config is None else config
    raw = c.get("EVEROS_PROFILE_EXCLUDE_CATEGORIES")
    if raw is None:
        return {cat.lower() for cat in PROFILE_EXCLUDE_CATEGORIES}
    text = str(raw).strip()
    if not text or text.lower() in ("none", "off", "-"):
        return set()
    return {part.strip().lower() for part in re.split(r"[,，]", text) if part.strip()}


def _profile_include_traits(config: dict | None = None) -> bool:
    c = cfg() if config is None else config
    return str(c.get("EVEROS_PROFILE_INCLUDE_TRAITS", "0")).strip().lower() in ("1", "true", "yes", "on")


_PROFILE_STOP_EN = frozenset({
    "a", "an", "the", "and", "or", "for", "with", "to", "of", "in", "on", "at",
    "by", "from", "as", "is", "are", "be", "been", "being", "that", "this",
    "these", "those", "it", "its", "their", "his", "her", "using", "use", "uses",
    "prefer", "prefers", "preferred", "like", "likes", "always", "default", "when",
})
_PROFILE_NEG_EN = re.compile(
    r"\b(?:no|not|never|avoid|refuse|refuses|forbid|forbids|without|disable|disabled|dont|don't|cannot|can't)\b",
    re.I,
)
_PROFILE_NEG_ZH = re.compile(r"禁止|严禁|拒绝|不要|不得|不可|不能|不采用|不进行|不在|不应|勿|免|非|无")
_PROFILE_NUM_RE = re.compile(r"\b\d+(?:\.\d+)*\b")
_PROFILE_EN_WORD_RE = re.compile(r"[a-z][a-z0-9_-]*")
_PROFILE_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_PROFILE_QUARTER_MAP = {"第一季度": " q1 ", "第二季度": " q2 ", "第三季度": " q3 ", "第四季度": " q4 "}


def _profile_norm(text: str) -> str:
    cleaned = re.sub(r"\b20\d{2}[-/]\d{1,2}[-/]\d{1,2}\b", "", str(text or "").lower())
    for zh, tag in _PROFILE_QUARTER_MAP.items():
        cleaned = cleaned.replace(zh, tag)
    cleaned = re.sub(r"[\s\W_]+", "", cleaned)
    return re.sub(r"[的了与及和并将对为在中下之]", "", cleaned)


def _profile_features(text: str) -> dict:
    low = re.sub(r"\b20\d{2}[-/]\d{1,2}[-/]\d{1,2}\b", "", str(text or "").strip().lower())
    for zh, tag in _PROFILE_QUARTER_MAP.items():
        low = low.replace(zh, tag)
    neg = bool(_PROFILE_NEG_EN.search(low) or _PROFILE_NEG_ZH.search(low))
    nums = set(_PROFILE_NUM_RE.findall(low))
    words = {w for w in _PROFILE_EN_WORD_RE.findall(low) if len(w) >= 2 and w not in _PROFILE_STOP_EN}
    cjk_clean = re.sub(r"[的了与及和并将对为在中下之]", "", "".join(_PROFILE_CJK_RUN_RE.findall(low)))
    if len(cjk_clean) >= 2:
        cjk_bg = {cjk_clean[i:i + 2] for i in range(len(cjk_clean) - 1)}
    else:
        cjk_bg = {cjk_clean} if cjk_clean else set()
    norm = re.sub(r"[\s\W_]+", "", low)
    return {"norm": norm, "tokens": cjk_bg | words | nums, "cjk_bg": cjk_bg,
            "words": words, "nums": nums, "neg": neg}


def _is_duplicate_profile(feat: dict, seen: list[dict]) -> bool:
    norm = feat["norm"]
    if not norm:
        return True
    for prev in seen:
        if norm == prev["norm"]:
            return True
        if feat["neg"] != prev["neg"]:
            continue
        # Preserve entries carrying differing numeric values (e.g. ports, limits, timeouts).
        if feat["nums"] and prev["nums"] and not (feat["nums"] <= prev["nums"] or prev["nums"] <= feat["nums"]):
            continue
        # Preserve differing ASCII/English entities and scopes (e.g. Python/backend vs TypeScript/frontend).
        if feat["words"] and prev["words"]:
            w_inter = len(feat["words"] & prev["words"])
            w_min = min(len(feat["words"]), len(prev["words"]))
            w_union = len(feat["words"] | prev["words"])
            if not feat["cjk_bg"] and not prev["cjk_bg"]:
                if w_min >= 4 and w_union and (w_inter / w_union) >= 0.75:
                    return True
                continue
            if w_min and (w_inter / w_min) < 0.50:
                continue
        shorter, longer = (norm, prev["norm"]) if len(norm) <= len(prev["norm"]) else (prev["norm"], norm)
        if len(shorter) >= 16 and shorter in longer:
            return True
        t1, t2 = feat["tokens"], prev["tokens"]
        if t1 and t2:
            inter = len(t1 & t2)
            union = len(t1 | t2)
            min_len = min(len(t1), len(t2))
            if min_len >= 8 and union and (inter / union) >= 0.60:
                return True
            if len(feat["cjk_bg"]) >= 12 and len(prev["cjk_bg"]) >= 12 and (inter / min_len) >= 0.55:
                return True
    return False


def _profile_entries(pdata: dict, with_ids: bool = False, *,
                     include_traits: bool = True,
                     exclude_categories: set[str] | None = None) -> list[tuple[str, str]]:
    excluded = exclude_categories or set()

    def tag(it):
        return f"（{it.get('item_id')}）" if with_ids and it.get("item_id") else ""

    entries = []
    for it in pdata.get("explicit_info") or []:
        cat = str(it.get("category") or "").strip()
        desc = str(it.get("description") or "").strip()
        if not desc:
            continue
        if excluded and cat.lower() in excluded:
            continue
        entries.append((f"- {cat}{tag(it)}：{clip(desc, 220)}", desc))
    if include_traits:
        for it in pdata.get("implicit_traits") or []:
            desc = str(it.get("description") or "").strip()
            if not desc:
                continue
            entries.append((f"- 特质{tag(it)}：{clip(desc, 160)}", desc))
    return entries


def _profile_lines(pdata: dict, with_ids: bool = False) -> list[str]:
    return [line for line, _ in _profile_entries(pdata, with_ids)]


def _read_jobs(jobs: dict, budget: float, *, operation: str | None = None) -> dict:
    """只等到共同 deadline；daemon 线程不会在 hook 退出时再等待网络。"""
    deadline = time.monotonic() + max(0.0, budget)
    results, completed = ReadResults(), queue.Queue()
    started = time.monotonic()
    operation = operation or uuid.uuid4().hex[:16]

    def run(name, path, body):
        remaining = min(budget, deadline - time.monotonic())
        if remaining <= 0:
            return
        for attempt in (1, 2):
            request_started = time.monotonic()
            remaining = min(budget, deadline - request_started)
            if remaining <= 0:
                return
            try:
                data = _check_response(api(path, body, timeout=remaining)).get("data")
                data = {} if data is None else data
                validate_read_data(data)
                status = "success" if time.monotonic() <= deadline else "late_result"
                log_read(operation, name, body, attempt, request_started, status)
                completed.put((name, data, None))
                return
            except Exception as exc:
                failure = read_failure(exc, body)
                log_read(operation, name, body, attempt, request_started, "error", failure)
                # Only retry safe reads with a transient transport/server error. A
                # HTTP 422 needs its error detail investigated, not a blind retry.
                remaining = min(budget, deadline - time.monotonic())
                delay = failure.get("retry_after", .2)
                if attempt == 1 and failure["retryable"] and remaining > max(.5, delay):
                    time.sleep(delay)
                    continue
                completed.put((name, None, failure))
                return

    if budget <= 0:
        return results
    for name, (path, body) in jobs.items():
        threading.Thread(target=run, args=(name, path, body), daemon=True).start()
    for _ in jobs:
        remaining = min(budget, deadline - time.monotonic())
        if remaining <= 0:
            break
        try:
            name, data, error = completed.get(timeout=remaining)
        except queue.Empty:
            break
        if error is not None:
            results.failures[name] = error
        else:
            results[name] = data
    for name in jobs.keys() - results.keys() - results.failures.keys():
        results.failures[name] = {"kind": "deadline", "retryable": True}
        log_read(operation, name, jobs[name][1], 0, started, "deadline")
    return results


def validate_read_data(data):
    if not isinstance(data, dict):
        raise APIResponseError("EverOS 返回了无效的 data 对象")
    for key in ("episodes", "profiles", "agent_cases", "agent_skills", "cases", "skills"):
        rows = data.get(key)
        if rows is not None and (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)):
            raise APIResponseError("EverOS 返回了无效的 " + key + " 列表")
    if "agent_memory" in data and data["agent_memory"] is not None:
        validate_read_data(data["agent_memory"])


class ReadResults(dict):
    """Keep successful empty reads distinct from failed or unfinished tracks."""
    def __init__(self):
        super().__init__()
        self.failures = {}


_READ_ERROR_CODES = frozenset({
    "InvalidParameter", "PROVIDER_NOT_CONFIGURED", "INVALID_INPUT",
    "invalid_request", "invalid_request_error", "invalid_parameter", "validation_error",
    "rate_limit_exceeded", "internal_error", "internal_server_error", "service_unavailable",
    "timeout", "retrieval_error",
})
_READ_ERROR_TYPES = frozenset({
    "missing", "value_error", "type_error", "string_type", "string_too_short", "string_too_long",
    "string_pattern_mismatch", "int_type", "int_parsing", "float_type", "float_parsing",
    "bool_type", "bool_parsing", "list_type", "dict_type", "model_type", "model_attributes_type",
    "enum", "literal_error", "greater_than", "greater_than_equal", "less_than", "less_than_equal",
    "finite_number", "extra_forbidden", "json_invalid",
})
_READ_ERROR_PARAMS = frozenset({
    "query", "user_id", "agent_id", "app_id", "project_id", "method", "top_k", "include_profile",
    "min_score", "memory_type", "memory_types", "filters", "page_size", "page", "limit",
    "sort_by", "sort_order", "enable_llm_rerank",
})
_READ_ERROR_LOCATIONS = _READ_ERROR_PARAMS | {"body", "path", "header", "__root__"}


def _read_error_location(value):
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= 8:
        return None
    location = []
    for part in value:
        if isinstance(part, str) and part in _READ_ERROR_LOCATIONS:
            location.append(part)
        elif type(part) is int and part >= 0:
            location.append("[index]")
        else:
            return None
    return location


def _read_error_projection(raw):
    """Only fixed diagnostic symbols survive; free text may echo private input."""
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("error"), dict):
        raw = raw["error"]
    projected = {}
    code = raw.get("code")
    if ((isinstance(code, str) and code in _READ_ERROR_CODES)
            or (type(code) is int and code in (400, 401, 403, 404, 408, 409, 413, 422, 429, 500, 502, 503, 504))):
        projected["code"] = code
    if isinstance(raw.get("type"), str) and raw["type"] in _READ_ERROR_TYPES:
        projected["type"] = raw["type"]
    if isinstance(raw.get("param"), str) and raw["param"] in _READ_ERROR_PARAMS:
        projected["param"] = raw["param"]
    location = _read_error_location(raw.get("loc"))
    if location is not None:
        projected["loc"] = location
    if isinstance(raw.get("detail"), list):
        details = []
        for row in raw["detail"][:4]:
            if not isinstance(row, dict):
                continue
            item = {}
            if isinstance(row.get("type"), str) and row["type"] in _READ_ERROR_TYPES:
                item["type"] = row["type"]
            location = _read_error_location(row.get("loc"))
            if location is not None:
                item["loc"] = location
            if item:
                details.append(item)
        if details:
            projected["detail"] = details
    return projected


def read_failure(exc: Exception, body: dict) -> dict:
    """Log allowlisted diagnostic symbols, never service messages or echoed input."""
    if isinstance(exc, quota.QuotaError):
        return exc.failure()
    failure = {"kind": "error", "exception": type(exc).__name__, "retryable": False}
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(exc, urllib.error.HTTPError):
        failure.update(kind="http", status=exc.code,
                       retryable=exc.code in (408, 429, 500, 502, 503, 504))
        try:
            raw = json.loads(exc.read(16384).decode("utf-8", "replace"))
        except Exception:
            raw = {}
        finally:
            try:
                exc.close()
            except Exception:
                pass
        failure.update(_read_error_projection(raw))
        if exc.headers:
            try:
                delay = float(exc.headers.get("Retry-After", "0"))
                if math.isfinite(delay) and delay > 0:
                    failure["retry_after"] = delay
            except ValueError:
                pass
            request_id = exc.headers.get("x-request-id") or exc.headers.get("x-correlation-id")
            if isinstance(request_id, str) and request_id:
                failure["request_id_sha256"] = hashlib.sha256(request_id.encode("utf-8", "replace")).hexdigest()
    elif isinstance(reason, (TimeoutError, socket.timeout)):
        failure.update(kind="timeout", retryable=True)
    elif isinstance(exc, (urllib.error.URLError, ConnectionError)):
        failure.update(kind="network", retryable=True)
    elif isinstance(reason, http.client.IncompleteRead):
        failure.update(kind="network", retryable=True)
    return failure


def log_read(operation, name, body, attempt, started, status, failure=None):
    event = {"event": "memory_read", "operation": operation, "track": name,
             "method": body.get("method", "get"), "attempt": attempt, "status": status,
             "elapsed_ms": round((time.monotonic() - started) * 1000)}
    if failure:
        event["failure"] = failure
    log(json.dumps(event, ensure_ascii=False, separators=(",", ":")))


def failure_label(failure):
    kind = failure.get("kind")
    if failure.get("code") == "quota_exceeded":
        return str(quota.QuotaError(failure["quota_type"], failure.get("balance")))
    if kind == "http":
        return "HTTP " + str(failure["status"])
    return {"deadline": "超过检索时限", "timeout": "网络超时", "network": "网络连接失败"}.get(kind, "请求失败")


def _search_body_from(body: dict, *, method: str, min_score: float | None = None) -> dict:
    """Rebuild a /api/v2/memory/search body with search-allowed fields only."""
    out = {"query": body["query"], "method": method, "top_k": body["top_k"]}
    if "user_id" in body:
        out["user_id"] = body["user_id"]
    if "agent_id" in body:
        out["agent_id"] = body["agent_id"]
    if "include_profile" in body:
        out["include_profile"] = body["include_profile"]
    if body.get("filters"):
        out["filters"] = body["filters"]
    if min_score is not None:
        out["min_score"] = min_score
    return out


def _agentic_jobs(jobs, deadline, reserve, notices, *, primary_budget, total_budget):
    """Each track can recover immediately, independently of slower siblings."""
    # Keep planned caps separate from absolute deadlines: subtracting a large
    # clock value can round the remaining duration above its configured budget.
    primary_deadline = deadline - reserve
    completed = queue.Queue()
    results, methods = ReadResults(), {}
    operation = uuid.uuid4().hex[:16]
    labels = {"v2u": "用户记忆", "v2a": "做法记忆"}

    def run(name, path, body):
        primary_method = body["method"]
        final, method, note = ReadResults(), primary_method, ""
        try:
            remaining = max(0.0, min(primary_budget, primary_deadline - time.monotonic()))
            primary = _read_jobs({name: (path, body)}, remaining, operation=operation)
            final = primary
            primary_failure = getattr(primary, "failures", {}).get(name, {})
            hard_quota = primary_failure.get("code") == "quota_exceeded"
            if hard_quota:
                note = f"（{labels.get(name, name)}：{failure_label(primary_failure)}）"
            elif name in labels and (name not in primary or not _has_search_hits(name, primary[name])):
                reason = "未命中" if name in primary else failure_label(primary_failure)
                active_method = primary_method
                need_hybrid = True
                if (name == "v2u" and path == "/api/v2/memory/context" and name not in primary
                        and primary_failure.get("kind") == "http" and primary_failure.get("status") in (404, 405, 501)):
                    agentic_body = _search_body_from(body, method="agentic")
                    downgraded = _read_jobs(
                        {name: ("/api/v2/memory/search", agentic_body)},
                        max(0.0, min(primary_budget, primary_deadline - time.monotonic())),
                        operation=operation,
                    )
                    downgraded_failure = getattr(downgraded, "failures", {}).get(name)
                    if downgraded_failure is None and name not in downgraded:
                        downgraded_failure = {"kind": "deadline", "retryable": True}
                        downgraded.failures[name] = downgraded_failure
                    if downgraded_failure and downgraded_failure.get("code") == "quota_exceeded":
                        final = downgraded
                        note = f"（{labels.get(name, name)}：{failure_label(downgraded_failure)}）"
                        need_hybrid = False
                    elif name in downgraded and _has_search_hits(name, downgraded[name]):
                        final, method = downgraded, "agentic"
                        note = f"（{labels[name]}的 context 不可用（HTTP {primary_failure['status']}），已降级 agentic。）"
                        need_hybrid = False
                    else:
                        final = downgraded
                        active_method = "context"
                        reason = (
                            f"不可用（HTTP {primary_failure['status']}），agentic "
                            f"{'未命中' if name in downgraded else failure_label(downgraded_failure)}"
                        )
                if need_hybrid:
                    hybrid = _search_body_from(
                        body,
                        method="hybrid",
                        min_score=_num("EVEROS_MIN_SCORE", .3) if name == "v2u" else None,
                    )
                    recovered = _read_jobs(
                        {name: ("/api/v2/memory/search", hybrid)},
                        max(0.0, min(reserve, deadline - time.monotonic())),
                        operation=operation,
                    )
                    if name in recovered:
                        final, method = recovered, "hybrid"
                        note = f"（{labels[name]}的 {active_method} {reason}，已回退 hybrid。）"
                    else:
                        failure = getattr(recovered, "failures", {}).get(name, {"kind": "deadline"})
                        if name not in final and failure.get("code") == "quota_exceeded":
                            final = recovered
                        note = f"（{labels[name]}的 {active_method} {reason}，hybrid 回退{failure_label(failure)}。）"
        except Exception as exc:
            final = ReadResults()
            final.failures[name] = read_failure(exc, body)
            note = f"（{labels.get(name, name)}检索{failure_label(final.failures[name])}。）"
        finally:
            completed.put((name, final, method, note))

    for name, (path, body) in jobs.items():
        threading.Thread(target=run, args=(name, path, body), daemon=True).start()
    pending = set(jobs)
    while pending:
        remaining = min(total_budget, deadline - time.monotonic())
        if remaining <= 0:
            break
        try:
            name, final, method, note = completed.get(timeout=remaining)
        except queue.Empty:
            break
        pending.remove(name)
        if name in final:
            results[name], methods[name] = final[name], method
        else:
            results.failures[name] = getattr(final, "failures", {}).get(name, {"kind": "deadline"})
        if note:
            notices.append(note)
    for name in pending:
        results.failures[name] = {"kind": "deadline", "retryable": True}
        if name in labels:
            notices.append(f"（{labels[name]}的 {jobs[name][1]['method']} / hybrid 检索超过总时限。）")
    return results, methods


def raise_read_quota_if_no_success(results) -> None:
    # A successful empty source is still a valid read, including partial fallback.
    if results:
        return
    failure = next((item for item in getattr(results, "failures", {}).values()
                    if item.get("code") == "quota_exceeded"), None)
    if failure:
        raise quota.QuotaError(failure["quota_type"], failure.get("balance"),
                               cached=failure.get("cached", False))


def profile_text(limit: int | None = None, with_ids: bool = False, budget: float | None = None) -> str:
    c = cfg()
    if limit is None:
        max_chars = 4000 if with_ids else int(_num("EVEROS_PROFILE_CHARS", PROFILE_CHARS))
    else:
        max_chars = int(limit)
    if max_chars <= 0:
        return ""
    sources = []
    if version() == "v2":
        sources.append(("/api/v2/memory/get", {"memory_type": "profile", "user_id": owner()}))
    if read_v1():
        sources.append(("/api/v1/memories/get", {"filters": {"user_id": owner()}, "memory_type": "profile"}))
    results = _read_jobs({path: (path, body) for path, body in sources}, READ_TIMEOUT * 2 if budget is None else budget)
    raise_read_quota_if_no_success(results)
    lines = []
    if with_ids:
        # Inspection/edit mode (memory_profile): keep all editable v2 item_ids visible
        # so duplicates or noisy categories can be cleaned via memory_fix_profile;
        # only suppress exact cross-source v1 overlaps.
        seen_v2_norms = set()
        seen_v1_keys = set()
        for path, _ in sources:
            profiles = (results.get(path) or {}).get("profiles") or []
            is_v2 = path.startswith("/api/v2")
            entries = _profile_entries(profiles[0].get("profile_data") or {}, with_ids=is_v2) if profiles else []
            for line, desc in entries:
                norm = _profile_norm(desc)
                if is_v2:
                    if norm:
                        seen_v2_norms.add(norm)
                    lines.append(line)
                else:
                    if (norm and norm in seen_v2_norms) or line[:40] in seen_v1_keys:
                        continue
                    seen_v1_keys.add(line[:40])
                    lines.append(line)
    else:
        excluded = _profile_excluded_categories(c)
        include_traits = _profile_include_traits(c)
        seen_profiles: list[dict] = []
        for path, _ in sources:
            profiles = (results.get(path) or {}).get("profiles") or []
            entries = _profile_entries(
                profiles[0].get("profile_data") or {},
                with_ids=False,
                include_traits=include_traits,
                exclude_categories=excluded,
            ) if profiles else []
            for line, desc in entries:
                feat = _profile_features(desc)
                if _is_duplicate_profile(feat, seen_profiles):
                    continue
                seen_profiles.append(feat)
                lines.append(line)
    out, used = [], 0
    for line in lines:
        sep = 1 if out else 0
        if used + sep + len(line) > max_chars:
            continue
        out.append(line)
        used += sep + len(line)
    return "\n".join(out)


def substantial(query: str) -> bool:
    """v1 没有得分没法过滤噪声，只在提问有实际内容时才带上 v1 结果。"""
    return len(re.sub(r"\s|[，。！？、,.!?~]", "", query)) >= 6


def _recall_text(row: dict, first: str, second: str, separator: str | None = None) -> str:
    values = [str(row.get(key) or "").strip() for key in (first, second)]
    if separator is None:
        return values[0] or values[1]
    return separator.join(values) if any(values) else ""


def _has_search_hits(name: str, data: dict) -> bool:
    if name == "v2u":
        if any(_recall_text(ep, "summary", "subject") for ep in data.get("episodes") or []):
            return True
        for profile in data.get("profiles") or []:
            pdata = profile.get("profile_data") or {}
            rows = (pdata.get("explicit_info") or []) + (pdata.get("implicit_traits") or [])
            if str(profile.get("description") or "").strip() or any(
                    str(row.get("description") or "").strip() for row in rows):
                return True
        return False
    return any(_recall_text(row, "task_intent", "key_insight", " → ") for row in data.get("agent_cases") or []) or any(
        _recall_text(row, "name", "description", "：") for row in data.get("agent_skills") or [])


def _has_qualified_practice_hits(data: dict, min_score: float = AGENT_MIN_SCORE) -> bool:
    return any(
        float(row.get("score") or 0) >= min_score and _recall_text(row, "task_intent", "key_insight", " → ")
        for row in data.get("agent_cases") or []
    ) or any(
        float(row.get("score") or 0) >= min_score and _recall_text(row, "name", "description", "：")
        for row in data.get("agent_skills") or []
    )


def _practice_relay_query(query: str, cited_episodes: list[dict]) -> str:
    """Extract compact entity/clue terms from context-cited episodes for a bounded practice hybrid relay."""
    clues: list[str] = []
    seen_norm: set[str] = {re.sub(r"\s+", "", query).lower()[:80]}
    for ep in cited_episodes[:2]:
        for field in ("subject", "summary"):
            val = re.sub(r"\s+", " ", str(ep.get(field) or "")).strip()
            if not val:
                continue
            norm = re.sub(r"\s+", "", val).lower()[:80]
            if norm and norm not in seen_norm:
                seen_norm.add(norm)
                clues.append(val[:180])
                break
    if not clues:
        return ""
    joined = f"{query} | {' ; '.join(clues)}" if query else " ; ".join(clues)
    return joined[:500].strip()


def search_items(query: str, top_k: int = 5, kind: str = "all", include_profile: bool = False,
                 budget: float | None = None, v1_episodes: int | None = None,
                 method: str = "hybrid", notices: list[str] | None = None, strict: bool = False,
                 *, app_id: str | None = None, project_id: str | None = None,
                 filters: dict | None = None) -> list[dict]:
    """并行查 v2 用户轨道、v2 agent 轨道、v1 旧库（过渡期），按得分门槛过滤后合并去重。"""
    if type(top_k) is not int or (top_k != -1 and not 1 <= top_k <= 100):
        raise ValueError("top_k must be -1 or in 1..100")
    if method not in ("hybrid", "agentic", "context"):
        raise ValueError("method must be hybrid, agentic, or context")
    if type(include_profile) is not bool:
        raise ValueError("include_profile must be bool")
    if filters is not None and not isinstance(filters, dict):
        raise ValueError("filters must be dict or None")
    if app_id is not None and not isinstance(app_id, str):
        raise ValueError("app_id must be str or None")
    if project_id is not None and not isinstance(project_id, str):
        raise ValueError("project_id must be str or None")
    clean_app_id = app_id.strip() if app_id is not None else ""
    clean_project_id = project_id.strip() if project_id is not None else ""
    deep = method in ("agentic", "context") and version() == "v2"
    total_budget = max(0.0, (agentic_timeout() if deep else READ_TIMEOUT * 2) if budget is None else budget)
    deadline = time.monotonic() + total_budget
    if total_budget <= 0:
        return []
    notes = notices if notices is not None else []
    if method in ("agentic", "context") and not deep:
        notes.append(f"（当前使用 v1，{method} 不可用，本次按 hybrid 检索。）")
    # Presentation truncation appends a notice. Keep the bridge's query budget
    # on the entire transmitted string, without adding display text to searches.
    q, k = str(query).strip()[:500], top_k
    jobs = {}
    if version() == "v2":
        if kind in ("all", "episodes"):
            if method == "context":
                body = {"user_id": owner(), "query": q, "method": "context",
                        "top_k": k, "include_profile": include_profile}
                if clean_app_id:
                    body["app_id"] = clean_app_id
                if clean_project_id:
                    body["project_id"] = clean_project_id
                if filters:
                    body["filters"] = filters
                jobs["v2u"] = ("/api/v2/memory/context", body)
            else:
                body = {"query": q, "user_id": owner(), "method": method, "top_k": k,
                        "include_profile": include_profile}
                if filters:
                    body["filters"] = filters
                if method == "hybrid":
                    body["min_score"] = _num("EVEROS_MIN_SCORE", 0.3)
                jobs["v2u"] = ("/api/v2/memory/search", body)
        if kind in ("all", "practices"):
            track_method = "agentic" if method == "context" else method
            jobs["v2a"] = ("/api/v2/memory/search", {
                "query": q, "agent_id": agent_id(), "method": track_method, "top_k": k})
            if method == "context" and kind == "practices":
                notes.append("（做法记忆不支持 context 检索，已直接使用 agentic 检索。）")
    if v1_episodes is None:
        v1_episodes = k
    if read_v1():
        types = {"episodes": ["episodic_memory"], "practices": ["agent_memory"]}.get(
            kind, ["episodic_memory", "agent_memory"])
        jobs["v1"] = ("/api/v1/memories/search", {"filters": {"user_id": owner()}, "query": q, "method": "hybrid",
                                                  "top_k": k, "memory_types": types})
    reserve = min(FALLBACK_TIMEOUT, total_budget / 3) if deep else 0.0
    agent_method = method
    if deep:
        results, methods = _agentic_jobs(jobs, deadline, reserve, notes,
                                        primary_budget=total_budget - reserve, total_budget=total_budget)
        agent_method = methods.get("v2a", jobs["v2a"][1]["method"] if "v2a" in jobs else method)
    else:
        results = _read_jobs(jobs, max(0.0, min(total_budget, deadline - time.monotonic())))
    raise_read_quota_if_no_success(results)
    if (deep and method == "context" and kind == "all" and "v2u" in results and "v2a" in jobs
            and getattr(results, "failures", {}).get("v2a", {}).get("code") != "quota_exceeded"):
        v2a_has_hits = (_has_search_hits("v2a", results.get("v2a") or {})
                        if agent_method == "agentic"
                        else _has_qualified_practice_hits(results.get("v2a") or {}))
        if not v2a_has_hits:
            cited_eps = [ep for ep in (results["v2u"].get("episodes") or []) if ep.get("cited") is True]
            relay_q = _practice_relay_query(q, cited_eps)
            relay_budget = min(READ_TIMEOUT, total_budget, deadline - time.monotonic())
            if relay_q and relay_budget > 0.5:
                relay = _read_jobs(
                    {"v2a": ("/api/v2/memory/search", {
                        "query": relay_q, "agent_id": agent_id(), "method": "hybrid", "top_k": k,
                    })},
                    relay_budget,
                    operation="context_practice_relay",
                )
                if "v2a" in relay and _has_qualified_practice_hits(relay["v2a"]):
                    results["v2a"] = relay["v2a"]
                    getattr(results, "failures", {}).pop("v2a", None)
                    agent_method = "hybrid"
                    notes.append("（已结合 context 核心引用线索接力补查做法记忆。）")
    if (method in ("agentic", "context") or strict) and jobs and not results:
        raise APIResponseError("记忆检索失败或超时，未获得任何成功轨道；请重试。")
    if strict and results:
        labels = {"v2u": "用户记忆", "v2a": "做法记忆", "v1": "v1 旧库"}
        missing = [labels[name] for name in jobs if name not in results]
        if missing:
            notes.append(f"（{'、'.join(missing)}检索失败或超时，以下仅展示成功轨道的结果。）")
    items = []
    v2u, v2a, v1 = results.get("v2u") or {}, results.get("v2a") or {}, results.get("v1") or {}

    def add(row, kind, text, source, **extra):
        import recall
        item = dict(id=row.get("id"), kind=kind, text=text, **extra)
        try:
            item = recall.snapshot(item, row, source)
        except OSError as exc:
            log(f"recall snapshot unavailable: {type(exc).__name__}")
        items.append(item)

    for ep in v2u.get("episodes") or []:
        extra = {"date": str(ep.get("timestamp", ""))[:10], "score": float(ep.get("score") or 0)}
        if ep.get("cited") is True:
            extra["cited"] = True
        add(ep, "episode", _recall_text(ep, "summary", "subject"), "v2/episode", **extra)
    for pr in v2u.get("profiles") or []:
        pdata = pr.get("profile_data") if isinstance(pr, dict) and "profile_data" in pr else None
        lines = _profile_lines(pdata)[:6] if pdata else [f"- {pr.get('description', '')}"]
        for line in lines:
            add({"id": "profile:" + line[:40], "description": line[2:]}, "profile", line[2:], "v2/profile")
    for key, kind, fields in (("agent_cases", "case", ("task_intent", "key_insight", " → ")),
                              ("agent_skills", "skill", ("name", "description", "："))):
        for row in v2a.get(key) or []:
            if agent_method == "agentic" or float(row.get("score") or 0) >= AGENT_MIN_SCORE:
                add(row, kind, _recall_text(row, *fields), "v2/" + kind)
    v1_limit = None if v1_episodes == -1 else v1_episodes
    for ep in (v1.get("episodes") or [])[:v1_limit]:
        add(ep, "episode", _recall_text(ep, "summary", "subject"), "v1/episode",
            date=str(ep.get("timestamp", ""))[:10], src="v1")
    agent = v1.get("agent_memory") or {}
    for key, kind, fields in (("cases", "case", ("task_intent", "key_insight", " → ")),
                              ("skills", "skill", ("name", "description", "："))):
        for row in agent.get(key) or []:
            if float(row.get("score") or 0) >= AGENT_MIN_SCORE:
                add(row, kind, _recall_text(row, *fields), "v1/" + kind)
    out, seen = [], set()
    for it in items:
        key = re.sub(r"\s", "", str(it["text"]))[:40]
        if it["text"] and key not in seen:
            seen.add(key)
            out.append(it)
    return out


def format_items_with_ids(items: list[dict], limit: int = 4000) -> tuple[str, list[str]]:
    """同时返回真实展示的条目 ID，正文里的换行不影响展示条目数。"""
    label = {"case": "[做法] ", "skill": "[技能] ", "profile": "[画像] "}
    lines, shown = [], []
    for it in items:
        head = f"[{it['date']}] " if it.get("date") else label.get(it["kind"], "")
        cited = "[cited] " if it.get("cited") is True else ""
        meta = (f" [id={it['ref']} source={it['source']} truncated={str(it['truncated']).lower()}]"
                if it.get("ref") else "")
        line = f"- {head}{cited}{clip(it['text'], 260)}{meta}"
        if sum(len(x) + 1 for x in lines) + len(line) > limit:
            break
        lines.append(line)
        if it.get("id") is not None:
            shown.append(str(it["id"]))
    return "\n".join(lines), shown


def format_items(items: list[dict], limit: int = 4000) -> str:
    return format_items_with_ids(items, limit)[0]


def search_text(query: str, top_k: int = 5, kind: str = "all", method: str = "hybrid", strict: bool = False,
                budget: float | None = None, context: str = "", session_id: str = "",
                *, app_id: str | None = None, project_id: str | None = None,
                filters: dict | None = None) -> str:
    import recall
    if context or session_id:
        if session_id and not context:
            with recall.locked(session_id) as state:
                context = recall.context_text(state)
        query = recall.query_text(query, context)
    notices = []
    options = {"method": method, "notices": notices, "strict": strict}
    if budget is not None:
        options["budget"] = budget
    if app_id is not None:
        options["app_id"] = app_id
    if project_id is not None:
        options["project_id"] = project_id
    if filters is not None:
        options["filters"] = filters
    items = search_items(query, top_k, kind, **options)
    prefix = "\n".join(notices)
    text, shown = format_items_with_ids(items, limit=max(0, 4000 - len(prefix) - bool(prefix)))
    if session_id:
        with recall.locked(session_id) as state:
            recall.record_coverage(state, query, items, shown)
    return prefix + "\n" + (text or "（没有相关记忆）") if prefix else text


def recent_text(days: int = 7, limit: int = 20) -> str:
    cutoff = time.time() - days * 86400
    rows = []
    if version() == "v2":
        try:
            out = api("/api/v2/memory/get", {"memory_type": "episode", "user_id": owner(), "page_size": min(limit, 100),
                                             "sort_by": "timestamp", "sort_order": "desc",
                                             "filters": {"timestamp": {"gte": int(cutoff * 1000)}}}, timeout=READ_TIMEOUT * 2)
            rows += (out.get("data") or {}).get("episodes") or []
        except Exception as exc:
            log(f"recent v2 failed: {exc!r}")
    if read_v1():
        page = 1
        while page <= 5:
            out = api("/api/v1/memories/get", {"filters": {"user_id": owner()}, "memory_type": "episodic_memory",
                                               "page": page, "page_size": 50}, timeout=READ_TIMEOUT * 2)
            eps = (out.get("data") or {}).get("episodes") or []
            fresh = [e for e in eps if ts_ms(str(e.get("timestamp"))) / 1000 >= cutoff]
            rows += fresh
            if len(fresh) < len(eps) or not eps:
                break
            page += 1
    rows.sort(key=lambda e: str(e.get("timestamp", "")), reverse=True)
    lines, seen = [], set()
    for ep in rows:
        text = ep.get("subject") or ep.get("summary") or ""
        if text[:40] in seen:
            continue
        seen.add(text[:40])
        lines.append(f"- [{str(ep.get('timestamp', ''))[:10]}] {clip(text, 160)}")
        if len(lines) >= limit:
            break
    return "\n".join(lines)


# ---------- 写：结构化记录 ----------

def _v2_messages(msgs: list[dict]) -> list[dict]:
    """v2 按 sender_id 归属：助手与工具消息统一记到 agent_id，原 agent 名放进 sender_name。"""
    out = []
    for m in msgs:
        m = dict(m)
        if m["role"] in ("assistant", "tool"):
            m.setdefault("sender_name", m.get("sender_id") or "agent")
            m["sender_id"] = agent_id()
        out.append(m)
    return out


def _split_batches(msgs: list[dict]) -> list[list[dict]]:
    batches, cur, size = [], [], 0
    for msg in msgs:
        n = len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
        if cur and (size + n > MAX_BODY_BYTES or len(cur) >= 400):
            batches.append(cur)
            cur, size = [], 0
        cur.append(msg)
        size += n
    if cur:
        batches.append(cur)
    return batches


def post_messages(session_id: str, msgs: list[dict], agent: bool = False, ver: str | None = None) -> str:
    ensure_writable()
    ver = ver or version()
    batches = _split_batches(msgs)
    status = ""
    for batch in batches:
        try:
            if ver == "v2":
                out = api("/api/v2/memory/add", {"session_id": session_id[:128], "async_mode": False,
                                                 "messages": _v2_messages(batch)})
            else:
                out = api("/api/v1/memories/agent" if agent else "/api/v1/memories",
                          {"user_id": owner(), "session_id": session_id[:128], "async_mode": False, "messages": batch})
            status = _write_status(out, {"accumulated", "extracted", "buffered", "no_extraction"}, "add")
        except Exception as exc:
            if status and quota.is_cached_refusal(exc):
                raise quota.WriteError("前序批次已确认写入，后续批次未完成；" + str(exc),
                                       [exc], attempted=1, progressed=True) from exc
            raise
    return status


def _write_status(out: dict, accepted: set[str], operation: str) -> str:
    out = _check_response(out)
    data = out.get("data")
    status = data.get("status") if isinstance(data, dict) else None
    if not isinstance(status, str) or status not in accepted:
        raise APIResponseError(f"EverOS {operation} 未完成：status={status!r}")
    return status


def flush(session_id: str, agent: bool = False, ver: str | None = None) -> str:
    ensure_writable()
    if (ver or version()) == "v2":
        out = api("/api/v2/memory/flush", {"session_id": session_id[:128]}, timeout=180)
    else:
        out = api("/api/v1/memories/agent/flush" if agent else "/api/v1/memories/flush",
                  {"user_id": owner(), "session_id": session_id[:128]}, timeout=180)
    return _write_status(out, {"extracted", "no_extraction"}, "flush")


def _conversation_ledger_path(conversation_id: str) -> Path | None:
    if not re.fullmatch(r"[\w.-]{1,160}", conversation_id) or conversation_id in (".", ".."):
        raise ValueError("conversation_id 不是有效的本机会话标识")
    candidates = [SESS_DIR / f"{conversation_id}.json"]
    if conversation_id.startswith("dw_") and len(conversation_id) > 3:
        candidates.append(SESS_DIR / f"doubao_{conversation_id[3:]}.json")
    elif re.fullmatch(r"\d{6,32}", conversation_id):
        candidates.append(SESS_DIR / f"doubao_{conversation_id}.json")
    for sp in candidates:
        if sp.is_symlink():
            raise ValueError("会话账本路径不能是符号链接")
        if sp.is_file():
            return sp
    return None


def ensure_session_binding(conversation_id: str, host: str = "", cwd: str = "", title: str = "") -> str | None:
    """Pre-bind a deterministic everos_session_id on Turn-1 prompt so Turn-1 memory_remember coalesces with Stop."""
    if write_mode() == "off" or not ready() or not conversation_id:
        return None
    if (not isinstance(conversation_id, str)
            or not re.fullmatch(r"[\w.-]{1,160}", conversation_id)
            or conversation_id in (".", "..")):
        raise ValueError("conversation_id 不是有效的本机会话标识")
    sp = SESS_DIR / f"{conversation_id}.json"
    if sp.is_symlink():
        raise ValueError("会话账本路径不能是符号链接")
    if sp.is_file():
        existing = str(load_state(sp).get("everos_session_id") or "")
        if existing:
            return existing
    SESS_DIR.mkdir(parents=True, exist_ok=True)
    with open(sp.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        st = load_state(sp)
        existing = str(st.get("everos_session_id") or "")
        if existing:
            return existing
        if st.get("identity") not in (None, _write_identity()):
            return None
        resolved_host = host or "claude_code"
        everos_sid = session_name([], resolved_host, cwd, conversation_id.removeprefix("session_"), title)
        st.update(
            claude_session_id=conversation_id,
            host=resolved_host,
            cwd=cwd,
            everos_session_id=everos_sid,
            api=version(),
            identity=_write_identity(),
            offset=int(st.get("offset", 0)),
            writes=int(st.get("writes", 0)),
            messages=int(st.get("messages", 0)),
            prebound=True,
        )
        save_state(sp, st)
        return everos_sid


def flush_memory(reason: str, session_id: str = "", conversation_id: str = "",
                 api_version: str | None = None, kind: str = "episodes") -> str:
    """Explicit extraction of one backend session or an already captured conversation.

    Conversation resolution and confirmation share the writer's lock. A flush never
    captures unsent text, and cannot prove that an episode/case is searchable.
    """
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise ValueError("reason 须为 1–500 字，说明为何现在需要抽取")
    if not isinstance(session_id, str) or not isinstance(conversation_id, str) or bool(session_id) == bool(conversation_id):
        raise ValueError("session_id 与 conversation_id 必须且只能提供一个")
    if api_version not in (None, "v1", "v2") or kind not in ("episodes", "practices"):
        raise ValueError("api_version 须为 v1/v2；kind 须为 episodes/practices")
    ensure_writable()
    if session_id:
        if not session_id.strip() or session_id != session_id.strip() or len(session_id) > 128:
            raise ValueError("session_id 须为写入回执中的完整标识，长度 1–128")
        ver = api_version or version()
        result = flush(session_id, agent=kind == "practices", ver=ver)
    else:
        sp = _conversation_ledger_path(conversation_id)
        if kind != "episodes":
            raise ValueError("conversation_id 只用于对话采集；做法请使用写入回执的 session_id")
        if sp is None:
            raise ValueError("该对话尚无已采集的会话账本；不能 flush 尚未写入的消息")
        with open(sp.with_suffix(".lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            st = load_state(sp)
            if st.get("identity") not in (None, _write_identity()):
                raise ValueError("会话账本与当前后端/用户身份不匹配")
            session_id = st.get("everos_session_id", "")
            ver = api_version or st.get("api", "v1")
            deferred = st.get("deferred_flush", {})
            if ver != st.get("api", "v1") and ver not in deferred:
                raise ValueError("该会话没有所选 API 版本的已确认写入")
            if not session_id or len(session_id) > 128:
                raise ValueError("会话账本缺少有效的 EverOS session_id")
            if (st.get("prebound") and st.get("writes", 0) == 0 and st.get("messages", 0) == 0
                    and not st.get("pending") and not deferred):
                raise ValueError("该对话尚无已写入的消息；不能 flush 尚未写入的会话")
            if ver == st.get("api", "v1") and not st.get("pending") and ver not in deferred:
                return f"{session_id}: api={ver}; 无待确认写入；未发送 flush。未采集文本不在本次范围内。"
            result = flush(session_id, ver=ver)
            if ver == st.get("api", "v1"):
                st["pending"] = False
            deferred.pop(ver, None)
            st.update(deferred_flush=deferred, last_flush_ms=int(time.time() * 1000), last_flush_status=result)
            save_state(sp, st)
    return (f"{session_id}: api={ver}; flush={result}；仅处理已确认写入，"
            "不包含未采集文本；episode/case 生成及搜索可见性须另行核对")


def _write_identity() -> str:
    return hashlib.sha256(json.dumps([cfg()["EVEROS_API_BASE"].rstrip("/"), owner(), agent_id()],
                                    ensure_ascii=False).encode()).hexdigest()


def prepare_session_version(st: dict, path: Path) -> None:
    """Preserve unconfirmed v2 metadata on a version switch; only v1 needs legacy flush."""
    if st.get("identity") not in (None, _write_identity()):
        raise ValueError("会话账本与当前后端/用户身份不匹配；请使用对应的数据目录")
    st["identity"] = _write_identity()
    previous = st.get("api", "v1")
    if previous == version() or not st.get("pending"):
        return
    if previous == "v1":
        res = flush(st["everos_session_id"], ver="v1")
        st.update(pending=False, last_flush_ms=int(time.time() * 1000), last_flush_status=res)
    else:
        st.setdefault("deferred_flush", {})[previous] = {
            "last_write_ms": st.get("last_write_ms"), "last_write_status": st.get("last_write_status")}
        st["pending"] = False
    save_state(path, st)


def remember(host: str, topic: str, content: str, user_said: str = "",
             conversation_id: str = "") -> str:
    """结构化记录：对齐官方连续 session_id 最佳实践，优先并入当前会话账本，否则写入宿主当日连续缓冲。"""
    ensure_writable()
    if not isinstance(conversation_id, str):
        raise ValueError("conversation_id 必须是字符串")
    sp = _conversation_ledger_path(conversation_id) if conversation_id else None
    t = int(time.time() * 1000)
    clean_topic = str(topic).strip()
    clean_content = str(content).strip()
    said = str(user_said).strip()
    if said:
        user_content = clip(said)
        head = f"[{clean_topic}]"
        assistant_content = clip(
            clean_content if not clean_topic or clean_content.startswith(head) else f"{head}\n{clean_content}"
        )
    else:
        user_content = clip(f"（{host} 记录）{clean_topic}")
        assistant_content = clip(clean_content)
    msgs = [{"role": "user", "sender_id": owner(), "timestamp": t - 1, "content": user_content},
            {"role": "assistant", "sender_id": host, "timestamp": t, "content": assistant_content}]
    if sp is not None:
        with open(sp.with_suffix(".lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            st = load_state(sp)
            prepare_session_version(st, sp)
            everos_sid = str(st.get("everos_session_id") or "")
            if 1 <= len(everos_sid) <= 128:
                add = post_messages(everos_sid, msgs)
                now_ms = int(time.time() * 1000)
                st.update(pending=True, api=version(), last_write_ms=now_ms,
                          last_write_status=add, writes=st.get("writes", 0) + 1,
                          messages=st.get("messages", 0) + len(msgs),
                          last_sent_role="assistant", has_user=True,
                          remember_turn={"at_ms": now_ms, "offset": int(st.get("offset", 0)),
                                         "has_user_said": bool(said)})
                record_curated_write()
                if version() == "v1":
                    time.sleep(1)
                    res = flush(everos_sid)
                    st.update(pending=False, last_flush_ms=int(time.time() * 1000), last_flush_status=res)
                    save_state(sp, st)
                    return f"{everos_sid}: v1 {add}/{res}"
                save_state(sp, st)
                return f"{everos_sid}: v2 {add}/deferred；session_id={everos_sid}；写入已确认，抽取及搜索可见性须另行核对"
    sid = f"{slug(host, 24) or 'agent'}_{datetime.now(CST):%Y%m%d}"
    add = post_messages(sid, msgs)
    record_curated_write()
    if version() == "v1":
        time.sleep(1)
        return f"{sid}: v1 {add}/{flush(sid)}"
    return f"{sid}: v2 {add}/deferred；session_id={sid}；写入已确认，抽取及搜索可见性须另行核对"


def _text_field(step: dict, key: str) -> str:
    value = step.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"做法步骤的 {key} 必须是字符串")
    return value.strip()


def validate_practice(steps, conclusion) -> None:
    """所有宿主共用的写前校验：MCP schema 之外，直接调用 core 的入口也要拦住。"""
    if not isinstance(steps, list) or len(steps) < PRACTICE_MIN_STEPS:
        raise ValueError(PRACTICE_STEPS_HINT)
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            raise ValueError(f"做法第 {i} 步必须是对象")
        if not _text_field(step, "action") or not _text_field(step, "result"):
            raise ValueError(f"做法第 {i} 步缺少 action 或 result")
        _text_field(step, "why")
        _text_field(step, "user_correction")
        if (step.get("outcome") or "ok") not in PRACTICE_OUTCOMES:
            raise ValueError(f"做法第 {i} 步的 outcome 只能是 {'、'.join(PRACTICE_OUTCOMES)}")
    if not isinstance(conclusion, str) or not conclusion.strip():
        raise ValueError("做法的 conclusion 不能为空：写根因、解法和验证方式")


def practice_messages(host: str, task: str, steps: list[dict], conclusion: str,
                      now_ms: int | None = None) -> list[dict]:
    """需求 → 每步（动作与原因 → 结果 → 没走通或意外时的复盘 → 用户纠正）→ 结论。

    v2 提炼 case 前由 LLM 判断轨迹里有没有试错、意外或用户纠正；判断时工具结果只看开头约 80 token，
    助手文字约 600 token。所以原因和复盘写进助手文字，用户纠正作为独立的 user 消息。
    """
    owner_id = owner()
    body = []
    for i, step in enumerate(steps, 1):
        action, result = _text_field(step, "action"), _text_field(step, "result")
        why, correction = _text_field(step, "why"), _text_field(step, "user_correction")
        mark = PRACTICE_OUTCOMES[step.get("outcome") or "ok"]
        body.append({"role": "assistant", "sender_id": host,
                     "content": clip(action + (f"\n原因：{why}" if why else "")),
                     "tool_calls": [{"id": f"call_{i}", "type": "function",
                                     "function": {"name": "step", "arguments": json.dumps(
                                         {"action": action}, ensure_ascii=False)}}]})
        body.append({"role": "tool", "sender_id": host, "tool_call_id": f"call_{i}",
                     "content": clip(f"【{mark[0]}】{result}" if mark else result)})
        if mark:
            body.append({"role": "assistant", "sender_id": host, "content": clip(f"{mark[1]}：{clip(result, 400)}")})
        if correction:
            body.append({"role": "user", "sender_id": owner_id, "content": clip(correction)})
    msgs = [{"role": "user", "sender_id": owner_id, "content": clip(task)}, *body,
            {"role": "assistant", "sender_id": host, "content": clip(conclusion)}]
    start = (int(time.time() * 1000) if now_ms is None else now_ms) - len(msgs)
    for offset, msg in enumerate(msgs):
        msg["timestamp"] = start + offset
    return msgs


def find_practice_case(session_id: str, since_ms: int, timeout: float = 10) -> dict | None:
    """在 v2 做法 case 里找本次写入生成的那条：同一 session，且不早于本次轨迹的首条消息。

    服务端按 session_id 过滤；本地仍逐条核对，同一天同一 topic 的旧 case 不算数。
    """
    out = api("/api/v2/memory/get", {"memory_type": "agent_case", "agent_id": agent_id(), "page_size": 20,
                                     "sort_by": "timestamp", "sort_order": "desc",
                                     "filters": {"session_id": session_id[:128]}}, timeout=timeout)
    for case in (out.get("data") or {}).get("agent_cases") or []:
        if case.get("session_id") == session_id[:128] and epoch_ms(case.get("timestamp")) >= since_ms - 1000:
            return case
    return None


def practice_case_note(session_id: str, since_ms: int, started: float) -> str:
    """写后回读：在 EVEROS_CASE_WAIT 秒内轮询 v2 做法 case，结果只作提示，不影响写入成败。"""
    wait = case_wait()
    if wait <= 0:
        return "v2 做法 case 未回读（EVEROS_CASE_WAIT=0）"
    deadline, error = started + wait, None
    while True:
        try:
            case = find_practice_case(session_id, since_ms,
                                      timeout=max(1.0, min(10.0, deadline - time.monotonic())))
            error = None
        except Exception as exc:
            case, error = None, exc
        if case:
            elapsed = time.monotonic() - started
            log(f"practice case {session_id} found {elapsed:.0f}s quality={case.get('quality_score')}")
            return f"v2 做法 case 已生成（质量 {case.get('quality_score')}，约 {elapsed:.0f} 秒）"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(CASE_POLL, remaining))
    if error is not None:
        log_error(f"practice case {session_id} check failed", error)
        return f"v2 做法 case 回读失败（{error}）；写入本身已完成"
    log(f"practice case {session_id} missing after {wait:.0f}s")
    return (f"v2 做法 case 在 {wait:.0f} 秒内没有生成。可能没通过 v2 的提炼筛选：步骤都是顺利执行、"
            "没写出失败尝试或意外发现、没有用户纠正，或者轨迹过长；也可能还在后台处理。"
            "轨迹消息已写入，搜索可见性尚未确认；稍后可用 memory_search(kind=practices) 复查")


def record_practice(host: str, topic: str, task: str, steps: list[dict], conclusion: str) -> str:
    """做法轨迹：需求 → 每步动作与结果 → 结论。过渡期双写 v1 agent 轨道；写完回读 v2 是否生成做法 case。"""
    ensure_writable()
    validate_practice(steps, conclusion)
    sid = f"agent_{datetime.now(CST):%Y%m%d}_{slug(topic) or 'practice'}"
    msgs = practice_messages(host, task, steps, conclusion)
    results, failures, v2_done = [], [], None
    progressed = False
    vers = ["v2", "v1"] if version() == "v2" and read_v1() else [version()]
    for ver in vers:
        add = None
        try:
            add = post_messages(sid, msgs, agent=True, ver=ver)
            progressed = True
            if ver == "v1":
                time.sleep(1)
                results.append(f"{ver} {add}/{flush(sid, agent=True, ver=ver)}")
            else:
                results.append(f"v2 {add}/deferred")
                if add == "extracted":
                    v2_done = time.monotonic()
        except Exception as exc:
            failures.append(exc)
            phase = f"（add={add}，flush 未完成）" if add is not None else ""
            results.append(f"{ver} failed{phase}: {exc!r}")
    result = f"{sid}: " + "; ".join(results)
    if failures:
        error = quota.WriteError("做法记录未完整写入；" + result, failures, len(vers), progressed)
        log_error("practice incomplete", error)
        raise error
    record_curated_write()
    if v2_done is not None:
        result += "；" + practice_case_note(sid, msgs[0]["timestamp"], v2_done)
    elif "v2" in vers:
        result += "；v2 抽取由服务端处理，做法 case 未回读；需要立即抽取时显式调用 memory_flush"
    return result


def fix_profile(operations: list[dict]) -> str:
    """v2 直接改画像：action=add/update/delete，type=explicit_info/implicit_traits，带 reason。"""
    ensure_writable()
    if version() != "v2":
        raise RuntimeError("编辑画像需要 v2（EVEROS_API_VERSION=v2）")
    selected = operations[:50]
    if not selected:
        raise ValueError("画像编辑至少需要一条操作")
    out = _check_response(api("/api/v2/memory/edit", {"user_id": owner(), "operations": selected}))
    data = out.get("data") or out
    if not isinstance(data, dict):
        raise APIResponseError("画像编辑返回了无效结果对象")
    results = data.get("results")
    if type(data.get("applied")) is not int or data.get("applied") != len(selected) or (isinstance(results, list) and any(
            not isinstance(it, dict) or it.get("error") or it.get("status") != "applied" for it in results)):
        raise APIResponseError(f"画像编辑未完整应用：applied={data.get('applied')!r}/{len(selected)}")
    record_curated_write()
    return json.dumps({"applied": data.get("applied"), "results": data.get("results")}, ensure_ascii=False)[:1500]


# ---------- 写：会话记录 → 消息 ----------

def read_new_entries(path: Path, offset: int) -> tuple[list[dict], int]:
    """从 offset 读完整行，返回 (entries, 新 offset)；不完整的末行留给下次。"""
    with open(path, "rb") as f:
        if offset > os.path.getsize(path):
            offset = 0  # 记录被重写，重读（重复内容交给 EverOS 合并）
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n") + 1
    entries = []
    for line in data[:end].splitlines():
        try:
            entries.append(json.loads(line))
        except Exception:
            continue
    return entries, offset + end


def is_antigravity_transcript(entries: list[dict], transcript: str = "") -> bool:
    if "/.gemini/antigravity" in transcript.replace("\\", "/"):
        return True
    return any(isinstance(o, dict) and "step_index" in o
               and o.get("type") in ("USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE", "CHECKPOINT", "GENERIC")
               for o in entries[:50])


def detect_host(entries: list[dict], transcript: str = "") -> str:
    if trae.is_trae(entries, transcript):
        return "trae"
    if is_antigravity_transcript(entries, transcript):
        return "antigravity"
    if "/.codex/" in transcript or any(o.get("type") in ("session_meta", "response_item") for o in entries[:50]):
        return "codex"
    # 桌面端（Kimi Work）与 Kimi Code CLI 的 wire.jsonl 同构，只能靠路径区分；必须先于 kimi 判断
    if "kimi-desktop" in transcript:
        return "kimi_desktop"
    if "/.kimi-code/" in transcript or any(o.get("type") in ("turn.prompt", "context.append_message")
                                           for o in entries[:50]):
        return "kimi"
    return "claude_code"


def antigravity_transcript(session_id: str = "", transcript_path: str = "") -> Path | None:
    """Antigravity 优先读取同目录未截断的 transcript_full.jsonl；缺少路径时按 conversationId 查找。"""
    if transcript_path:
        p = Path(transcript_path)
        if p.name == "transcript.jsonl":
            full = p.with_name("transcript_full.jsonl")
            if full.is_file():
                return full
        if p.is_file():
            return p
    if not session_id:
        return None
    gemini = Path(os.environ.get("EVEROS_INSTALL_HOME") or Path.home()) / ".gemini"
    for pattern in (
        f"antigravity*/brain/{session_id}/.system_generated/logs/transcript_full.jsonl",
        f"antigravity*/brain/{session_id}/.system_generated/logs/transcript.jsonl",
    ):
        hits = sorted(gemini.glob(pattern))
        if hits:
            return hits[0]
    return None


def kimi_transcript(session_id: str) -> Path | None:
    """Kimi Code 的 hook 不带记录路径，按 session_id 找 wire.jsonl。"""
    sid = session_id.removeprefix("session_")
    base = Path(os.environ.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code") / "sessions"
    hits = sorted(base.glob(f"*/session_{sid}/agents/main/wire.jsonl"))
    return hits[0] if hits else None


def desktop_home() -> Path:
    """Kimi Work 桌面端内嵌 kimi-code 的 home（daimon 托管，App 升级可能重建）。"""
    if os.environ.get("EVEROS_KIMI_DESKTOP_HOME"):
        return Path(os.environ["EVEROS_KIMI_DESKTOP_HOME"]).expanduser()
    return (Path.home() / "Library/Application Support/kimi-desktop/daimon-share/daimon"
            / "runtime/kimi-code/home")


def desktop_transcript(session_id: str) -> Path | None:
    """桌面端会话目录是 sessions/wd_*/<conv-xxx>/agents/main/wire.jsonl，先查 session_index.jsonl 精确映射。"""
    if not session_id or session_id.startswith("ctitle-"):  # ctitle-* 是标题生成侧会话，不采集
        return None
    home = desktop_home()
    idx = home / "session_index.jsonl"
    if idx.is_file():
        try:  # 索引按时间追加，倒序找最新映射
            for line in reversed(idx.read_text(encoding="utf-8").splitlines()):
                if f'"sessionId":"{session_id}"' not in line:
                    continue
                p = Path(json.loads(line).get("sessionDir") or "") / "agents/main/wire.jsonl"
                if p.is_file():
                    return p
        except Exception:
            pass
    hits = sorted(home.glob(f"sessions/*/{session_id}/agents/main/wire.jsonl"))
    return hits[0] if hits else None


def _monotonic(msgs: list[dict]) -> list[dict]:
    last = 0  # EverOS 要求时间单调；同毫秒的往后挪 1ms
    for msg in msgs:
        if msg["timestamp"] <= last:
            msg["timestamp"] = last + 1
        last = msg["timestamp"]
    return msgs


def _claude_user_text(content) -> str | None:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in content):
            return None
        text = "\n".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text")
    else:
        return None
    text = _REMINDER.sub("", strip_injected_memory(text)).strip()
    if text.startswith(("<command-name>", "<command-message>")):
        name = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
        cargs = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        text = " ".join(x.group(1).strip() for x in (name, cargs) if x and x.group(1).strip())
    if not text or text.startswith(_SKIP_PREFIX):
        return None
    return text


def split_botmux(text: str) -> tuple[str, dict]:
    """botmux 转来的飞书消息：剥掉脚手架，按 <sender> 标注真实发送者。"""
    if "<user_message>" not in text:
        return text, {"sender_id": owner()}
    inner = re.search(r"<user_message>(.*?)</user_message>", text, re.S)
    body = (inner.group(1) if inner else text).strip()
    body = re.sub(r"^\[本条是话题内的回复[^\]]*\]\s*", "", body)
    who = re.search(r'<sender[^>]*?name="([^"]*)"[^>]*?email="([^"]*)"', text)
    name, email = (who.group(1), who.group(2)) if who else ("", "")
    local = email.split("@")[0]
    aliases = {a.strip() for a in cfg().get("EVEROS_OWNER_ALIASES", "").split(",") if a.strip()}
    if local and local in aliases:
        return f"（飞书经 botmux）{body}", {"sender_id": owner()}
    sid = f"feishu_{local or 'unknown'}"
    return f"（飞书经 botmux，发送者 {name or '未知'}）{body}", {"sender_id": sid, "sender_name": name or sid}


def botmux_reply(cmd: str) -> str | None:
    """botmux 会话里助手的正式回复走 `botmux send`，从命令里取出发到飞书的正文。"""
    cmd = cmd.strip()
    if not cmd.startswith("botmux send"):
        return None
    heredoc = re.search(r"<<-?\s*['\"]?(\w+)['\"]?\s*\n(.*?)\n\1\s*$", cmd, re.S)
    if heredoc:
        return heredoc.group(2).strip() or None
    try:
        parts = shlex.split(cmd)[2:]
    except ValueError:
        return None
    text, skip = [], False
    for tok in parts:
        if skip:
            skip = False
        elif tok in ("--mention", "--reply-to", "--chat", "--thread", "--file"):
            skip = True
        elif not tok.startswith("--"):
            text.append(tok)
    return " ".join(text).strip() or None


def messages_claude(entries: list[dict], host: str = "claude_code") -> list[dict]:
    msgs: list[dict] = []
    ask_ids: set[str] = set()
    buf: list[str] = []
    buf_ts = 0
    skip_heartbeat = False

    def flush_assistant():
        nonlocal buf, buf_ts
        if buf:
            msgs.append({"role": "assistant", "sender_id": host, "timestamp": buf_ts,
                         "content": clip("\n\n".join(buf))})
            buf, buf_ts = [], 0

    for o in entries:
        if o.get("isSidechain") or o.get("isMeta"):
            continue
        t, m = o.get("type"), (o.get("message") or {})
        content = m.get("content")
        if t == "assistant" and isinstance(content, list):
            if skip_heartbeat:
                continue
            for c in content:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "text" and c.get("text", "").strip():
                    buf.append(c["text"].strip())
                    buf_ts = ts_ms(o.get("timestamp"))
                elif c.get("type") == "tool_use" and c.get("name") == "AskUserQuestion":
                    ask_ids.add(c.get("id", ""))
                elif c.get("type") == "tool_use" and c.get("name") == "Bash":
                    reply = botmux_reply(str((c.get("input") or {}).get("command", "")))
                    if reply:
                        buf.append(f"（经 botmux 发到飞书）{reply}")
                        buf_ts = ts_ms(o.get("timestamp"))
        elif t == "user":
            raw_text = content if isinstance(content, str) else (
                "\n".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text")
                if isinstance(content, list) else ""
            )
            if is_heartbeat_text(raw_text):
                flush_assistant()
                skip_heartbeat = True
                continue
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") in ask_ids:
                        r = c.get("content")
                        if isinstance(r, list):
                            r = "\n".join(x.get("text", "") for x in r if isinstance(x, dict))
                        flush_assistant()
                        skip_heartbeat = False
                        msgs.append({"role": "user", "sender_id": owner(), "timestamp": ts_ms(o.get("timestamp")),
                                     "content": clip(f"（回答选择题）{r}")})
            text = _claude_user_text(content)
            if text:
                flush_assistant()
                skip_heartbeat = False
                text, sender = split_botmux(text)
                msgs.append({"role": "user", **sender, "timestamp": ts_ms(o.get("timestamp")), "content": clip(text)})
    flush_assistant()
    return _monotonic(msgs)


def _codex_turn_id(entry: dict, current: str | None) -> str | None:
    p = entry.get("payload") or {}
    stamped = (p.get("internal_chat_message_metadata_passthrough") or {}).get("turn_id") or p.get("turn_id")
    if stamped is not None and str(stamped).strip():
        return str(stamped).strip()
    return current


def _codex_user_text(raw: str, user_prompt: str | None = None) -> str | None:
    """对齐官方 EverMind-AI/Plugins/codex：有 turn_id 提问记录时精确比对用户原话，无记录时按脚手架特征剔除。"""
    text = _EXTERNAL_CODEX_PAGE.sub("", strip_injected_memory(raw)).strip()
    if not text:
        return None
    if "<user_message>" in text:
        return text
    if isinstance(user_prompt, str) and user_prompt.strip():
        clean_prompt = _EXTERNAL_CODEX_PAGE.sub("", strip_injected_memory(user_prompt)).strip()
        if not clean_prompt or clean_prompt.startswith(_SKIP_PREFIX):
            return None
        key = clean_prompt[:200]
        if not key or key not in text:
            return None
        if text.startswith(_CODEX_SCAFFOLD) and not clean_prompt.startswith(_CODEX_SCAFFOLD):
            return clean_prompt
        return text
    if text.startswith(_CODEX_SCAFFOLD + _SKIP_PREFIX):
        return None
    return text


def messages_codex(entries: list[dict], host: str = "codex",
                   turn_prompts: dict[str, str] | None = None) -> list[dict]:
    """Codex rollout：response_item 里 role=user 的原话（剔除脚手架与定时心跳）与 role=assistant 的输出。"""
    msgs: list[dict] = []
    current_turn: str | None = None
    skip_heartbeat = False
    for o in entries:
        if o.get("type") == "turn_context":
            current_turn = _codex_turn_id(o, current_turn)
            continue
        p = o.get("payload") or {}
        if o.get("type") != "response_item" or p.get("type") != "message" or p.get("role") not in ("user", "assistant"):
            continue
        turn_id = _codex_turn_id(o, current_turn)
        if turn_id is not None:
            current_turn = turn_id
        parts = [c.get("text", "") for c in p.get("content") or []
                 if isinstance(c, dict) and c.get("type") in ("input_text", "output_text")]
        text = "\n".join(x for x in parts if x).strip()
        if not text:
            continue
        if p["role"] == "user":
            if is_heartbeat_text(text):
                skip_heartbeat = True
                continue
            recorded = (turn_prompts or {}).get(turn_id) if turn_id else None
            cleaned = _codex_user_text(text, recorded)
            if not cleaned:
                continue
            skip_heartbeat = False
            cleaned, sender = split_botmux(cleaned)
            msgs.append({"role": "user", **sender, "timestamp": ts_ms(o.get("timestamp")), "content": clip(cleaned)})
        elif skip_heartbeat:
            continue
        elif msgs and msgs[-1]["role"] == "assistant":
            msgs[-1]["content"] = clip(msgs[-1]["content"] + "\n\n" + text)
            msgs[-1]["timestamp"] = ts_ms(o.get("timestamp"))
        else:
            msgs.append({"role": "assistant", "sender_id": host, "timestamp": ts_ms(o.get("timestamp")),
                         "content": clip(text)})
    return _monotonic(msgs)


def messages_trae(entries: list[dict], host: str = "trae") -> list[dict]:
    """TraeX original dialogue, from modern mutations or legacy response items."""
    msgs = []
    skip_heartbeat = False
    for entry in trae.message_entries(entries):
        item = entry["payload"]
        text = "\n".join(part.get("text", "") for part in item.get("content", [])
                         if isinstance(part, dict) and part.get("type") in ("input_text", "output_text")).strip()
        if not text:
            continue
        if item["role"] == "user":
            if is_heartbeat_text(text):
                skip_heartbeat = True
                continue
            text = strip_injected_memory(text).strip()
            if not text:
                continue
            kinds = (item.get("internal_chat_message_metadata_passthrough") or {}).get("content_item_kinds")
            # Explicit user.text wins over a prefix that merely resembles scaffolding.
            if kinds is None and text.startswith(_CODEX_SCAFFOLD + _SKIP_PREFIX + (
                    "<system-reminder>", "<skills_instructions>", "<plugins_instructions>", "<collaboration_mode>",
                    "<multi_agent_mode>", "# Environment")):
                continue
            skip_heartbeat = False
            text, sender = split_botmux(text)
        elif skip_heartbeat:
            continue
        else:
            sender = {"sender_id": host}
        msgs.append({"role": item["role"], **sender, "timestamp": ts_ms(entry.get("timestamp")), "content": clip(text)})
    return _monotonic(msgs)


def messages_kimi(entries: list[dict], host: str = "kimi") -> list[dict]:
    """Kimi Code / Kimi Work 桌面端 wire.jsonl：用户原话在 context.append_message（origin=user），回复在 content.part（text）。"""
    msgs: list[dict] = []
    skip_heartbeat = False
    for o in entries:
        t = o.get("type")
        if t == "context.append_message":
            m = o.get("message") or {}
            if m.get("role") != "user" or (m.get("origin") or {}).get("kind") != "user":
                continue
            text = "\n".join(c.get("text", "") for c in m.get("content") or [] if isinstance(c, dict)
                             and c.get("type") == "text")
            text = strip_injected_memory(_DESKTOP_META.sub("", text)).strip()  # 桌面端 <meta .../> 前导脚手架
            if is_heartbeat_text(text):
                skip_heartbeat = True
                continue
            if text:
                skip_heartbeat = False
                text, sender = split_botmux(text)
                msgs.append({"role": "user", **sender, "timestamp": int(o.get("time") or 0) or ts_ms(None),
                             "content": clip(text)})
        elif t == "context.append_loop_event":
            if skip_heartbeat:
                continue
            ev = o.get("event") or {}
            part = ev.get("part") or {}
            if ev.get("type") != "content.part" or part.get("type") != "text" or not str(part.get("text", "")).strip():
                continue
            stamp = int(o.get("time") or 0) or ts_ms(None)
            if msgs and msgs[-1]["role"] == "assistant":
                sep = "" if msgs[-1].get("_step") == ev.get("stepUuid") else "\n\n"  # 跨步骤（中间有工具调用）分段
                msgs[-1]["content"] = clip(msgs[-1]["content"] + sep + str(part["text"]))
                msgs[-1]["timestamp"] = stamp
                msgs[-1]["_step"] = ev.get("stepUuid")
            else:
                msgs.append({"role": "assistant", "sender_id": host, "timestamp": stamp,
                             "content": clip(str(part["text"])), "_step": ev.get("stepUuid")})
    for m in msgs:
        m.pop("_step", None)
    return _monotonic(msgs)


def messages_mimo(rows: list[dict], host: str = "mimocode") -> list[dict]:
    """MiMoCode Plugin session.post 的 TrajectoryMessage 切片：用户/助手可见文本，剔除 synthetic 与 reasoning。"""
    msgs: list[dict] = []
    skip_heartbeat = False
    for row in rows or []:
        if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
            continue
        texts = []
        for part in row.get("parts") or []:
            if not isinstance(part, dict) or part.get("type") != "text":
                continue
            if part.get("synthetic") or part.get("ignored"):
                continue
            text = str(part.get("text") or "").strip()
            if text:
                texts.append(text)
        content = "\n".join(texts).strip()
        if row.get("role") == "user":
            content = strip_injected_memory(content).strip()
            if is_heartbeat_text(content):
                skip_heartbeat = True
                continue
            if content:
                skip_heartbeat = False
        elif row.get("role") == "assistant":
            if skip_heartbeat:
                continue
            content = str(row.get("finalText") or content).strip()
        if not content:
            continue
        created = int(row.get("created") or 0) or int((row.get("time") or {}).get("created") or 0)
        if 0 < created < 10**12:  # 秒级时间戳升到毫秒
            created *= 1000
        msgs.append({"role": row["role"],
                     "sender_id": owner() if row["role"] == "user" else host,
                     "timestamp": created or ts_ms(None),
                     "content": clip(content)})
    return _monotonic(msgs)


_ANTIGRAVITY_META = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|CONTEXT_SUMMARY)>.*?"
    r"</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|CONTEXT_SUMMARY)>",
    re.S,
)


def clean_antigravity_text(content) -> str | None:
    """提取 Antigravity 用户提问正文：剥离 <USER_REQUEST> 包装、附加元数据与系统提醒。"""
    if not isinstance(content, str):
        return None
    requests = [m.strip() for m in re.findall(r"<USER_REQUEST>(.*?)</USER_REQUEST>", content, re.S) if m.strip()]
    text = "\n\n".join(requests) if requests else _ANTIGRAVITY_META.sub("", content)
    text = _REMINDER.sub("", strip_injected_memory(text)).strip()
    if not text or text.startswith(_SKIP_PREFIX):
        return None
    return text


def messages_antigravity(entries: list[dict], host: str = "antigravity") -> list[dict]:
    """Google Antigravity transcript(_full).jsonl：USER_INPUT 为用户提问，PLANNER_RESPONSE 为助手回复。"""
    deduped: list[dict] = []
    for o in entries:
        if not isinstance(o, dict) or o.get("status") == "ERROR":
            continue
        idx = o.get("step_index")
        if isinstance(idx, int):
            while deduped and isinstance(deduped[-1].get("step_index"), int) and deduped[-1]["step_index"] >= idx:
                deduped.pop()
        deduped.append(o)
    msgs: list[dict] = []
    buf: list[str] = []
    buf_ts = 0
    skip_heartbeat = False

    def flush_assistant():
        nonlocal buf, buf_ts
        if buf:
            msgs.append({"role": "assistant", "sender_id": host, "timestamp": buf_ts,
                         "content": clip("\n\n".join(buf))})
            buf, buf_ts = [], 0

    for o in deduped:
        t = o.get("type")
        src = o.get("source")
        stamp = ts_ms(o.get("created_at") or o.get("timestamp"))
        if t == "USER_INPUT" and src in (None, "USER_EXPLICIT"):
            raw_content = o.get("content")
            if isinstance(raw_content, str) and is_heartbeat_text(_ANTIGRAVITY_META.sub("", raw_content)):
                flush_assistant()
                skip_heartbeat = True
                continue
            text = clean_antigravity_text(raw_content)
            if text:
                flush_assistant()
                skip_heartbeat = False
                text, sender = split_botmux(text)
                msgs.append({"role": "user", **sender, "timestamp": stamp, "content": clip(text)})
        elif t == "PLANNER_RESPONSE" and src in (None, "MODEL"):
            if skip_heartbeat:
                continue
            text = str(o.get("content") or "").strip()
            if text:
                buf.append(text)
                buf_ts = stamp
            for tc in o.get("tool_calls") or []:
                if not isinstance(tc, dict) or tc.get("name") != "run_command":
                    continue
                args = tc.get("args") or {}
                cmd = str(args.get("CommandLine") or args.get("command") or "")
                reply = botmux_reply(cmd)
                if reply:
                    buf.append(f"（经 botmux 发到飞书）{reply}")
                    buf_ts = stamp
    flush_assistant()
    return _monotonic(msgs)


def session_name(entries: list[dict], host: str, cwd: str, sid: str, title: str = "") -> str:
    first_ts = None
    for o in entries:
        if o.get("type") == "custom-title" and o.get("customTitle"):
            title = o["customTitle"]
        if first_ts is None and (o.get("timestamp") or o.get("created_at")):
            first_ts = o.get("timestamp") or o.get("created_at")
    day = (datetime.fromisoformat(first_ts.replace("Z", "+00:00")).astimezone(CST) if first_ts
           else datetime.now(CST))
    prefix = {"claude_code": "cc", "codex": "cx", "trae": "tx", "kimi": "km", "kimi_desktop": "kw",
              "mimocode": "mc", "antigravity": "ag"}.get(host, slug(host, 12) or "agent")
    # TraeX uses UUIDv7: the first eight characters are a coarse timestamp,
    # shared by sessions started within about a minute. Keep the complete ID.
    session_suffix = sid if host == "trae" else sid[:8]
    return f"{prefix}_{day:%Y%m%d}_{slug(title or Path(cwd or 'x').name) or 'session'}_{session_suffix}"


def _turn_prompts(sid: str) -> dict[str, str]:
    import recall
    st = load_state(recall.state_path(sid))
    if st.get("identity") not in (None, recall.identity(), _write_identity()):
        return {}
    raw = st.get("turn_prompts")
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, str) and v.strip()}


def is_subagent_payload(payload: dict) -> bool:
    event = str(payload.get("hook_event_name") or os.environ.get("EVEROS_HOOK_EVENT") or "")
    return bool(event == "SubagentStop" or payload.get("agent_transcript_path") or payload.get("parent_session_id"))


def _parse_host_entries(entries: list[dict], host: str, sid: str) -> list[dict]:
    if host == "codex":
        return messages_codex(entries, host, turn_prompts=_turn_prompts(sid))
    parse = {"trae": messages_trae, "antigravity": messages_antigravity,
             "kimi": messages_kimi, "kimi_desktop": messages_kimi}.get(host, messages_claude)
    return parse(entries, host)


def _dedupe_remember_msgs(st: dict, offset: int, msgs: list[dict]) -> list[dict]:
    """同轮已通过 memory_remember(conversation_id=...) 写入时，避免紧随其后的 Stop 重复上传整轮长回复。"""
    rt = st.pop("remember_turn", None)
    if not isinstance(rt, dict):
        return msgs
    now_ms = int(time.time() * 1000)
    if rt.get("offset") != offset or now_ms - int(rt.get("at_ms", 0)) > REMEMBER_DEDUPE_MS:
        return msgs
    user_indices = [i for i, m in enumerate(msgs) if m.get("role") == "user"]
    if len(user_indices) != 1:
        return msgs
    first_user = user_indices[0]
    leading = msgs[:first_user]
    if rt.get("has_user_said"):
        return leading
    shortened = [msgs[first_user]]
    for m in msgs[first_user + 1:]:
        if m.get("role") == "assistant":
            brief = compact_eco_text(m.get("content", ""), "assistant", limit=240)
            note = "…[本轮结论已由 memory_remember 结构化入库]"
            shortened.append({**m, "content": f"{brief}\n{note}" if brief else note})
        else:
            shortened.append(m)
    return leading + shortened


def write_turns(payload: dict) -> None:
    ensure_writable()
    if is_subagent_payload(payload):
        return
    event = str(payload.get("hook_event_name") or os.environ.get("EVEROS_HOOK_EVENT") or "")
    if event == "Stop" and payload.get("fullyIdle") is False:
        return
    sid = str(payload.get("session_id") or payload.get("conversationId") or "")
    raw_tpath = str(payload.get("transcript_path") or payload.get("transcriptPath") or "")
    tpath = Path(raw_tpath)
    host_hint = os.environ.get("EVEROS_HOST", "")
    cwd = str(payload.get("cwd") or ((payload.get("workspacePaths") or [""])[0]
              if isinstance(payload.get("workspacePaths"), list) and payload.get("workspacePaths") else ""))
    if host_hint == "antigravity" or "conversationId" in payload or "transcriptPath" in payload:
        resolved = antigravity_transcript(sid, raw_tpath)
        if resolved is not None:
            tpath = resolved
    if not tpath.is_file() and sid:
        if host_hint == "trae":
            tpath = trae.transcript(sid) or tpath
            if not tpath.is_file():
                raise FileNotFoundError(f"TraeX rollout not found for session {sid}")
        elif host_hint == "antigravity":
            tpath = antigravity_transcript(sid, raw_tpath) or tpath
        elif host_hint == "kimi_desktop" or sid.startswith(("conv-", "ctitle-")):
            tpath = desktop_transcript(sid) or tpath
        elif host_hint == "kimi" or str(payload.get("client_type", "")).startswith("kimi"):
            tpath = kimi_transcript(sid) or tpath
    if not sid or not tpath.is_file():
        return
    SESS_DIR.mkdir(parents=True, exist_ok=True)
    sp = SESS_DIR / f"{sid}.json"
    with open(sp.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)  # 同一会话的 Stop / SessionEnd 串行
        st = load_state(sp)
        path_changed = bool(st.get("transcript_path") and Path(str(st.get("transcript_path"))) != tpath)
        offset = 0 if path_changed else int(st.get("offset", 0))
        entries, new_offset = read_new_entries(tpath, offset)
        head = None
        if st.get("everos_session_id") and not st.get("prebound"):
            host = st.get("host") or "claude_code"
        else:
            head, _ = read_new_entries(tpath, 0) if offset else (entries, 0)
            host = ("trae" if host_hint == "trae" else
                    "antigravity" if host_hint == "antigravity" else detect_host(head, str(tpath)))
        msgs = _parse_host_entries(entries, host, sid)
        has_user_now = any(m.get("role") == "user" for m in msgs)
        session_has_user = bool(st.get("has_user") or st.get("messages", 0) > 0 or has_user_now)
        if not session_has_user and not st.get("pending") and not st.get("deferred_flush"):
            return
        if path_changed:
            st["offset"] = 0
            st["transcript_path"] = str(tpath)
        if not st.get("everos_session_id"):
            if head is None:
                head, _ = read_new_entries(tpath, 0) if offset else (entries, 0)
            st.update(claude_session_id=sid, host=host, cwd=cwd, transcript_path=str(tpath),
                      everos_session_id=session_name(head, host, cwd,
                                                     sid.removeprefix("session_"), str(payload.get("session_title") or
                                                     payload.get("thread_name") or payload.get("session_name") or "")))
        elif st.get("prebound"):
            if st.get("writes", 0) == 0 and not st.get("pending") and not st.get("deferred_flush"):
                if head is None:
                    head, _ = read_new_entries(tpath, 0) if offset else (entries, 0)
                st["everos_session_id"] = session_name(
                    head, host, cwd or str(st.get("cwd") or ""), sid.removeprefix("session_"),
                    str(payload.get("session_title") or payload.get("thread_name") or payload.get("session_name") or ""),
                )
            st.update(claude_session_id=sid, host=host, cwd=cwd or str(st.get("cwd") or ""), transcript_path=str(tpath))
            st.pop("prebound", None)
        prepare_session_version(st, sp)
        if session_has_user:
            st["has_user"] = True
        # Persist validated source identity before the first network write, but
        # never acknowledge bytes when parsing or writing fails.
        if not sp.exists():
            save_state(sp, st)
        policy = write_policy()
        if not policy["auto_capture"]:
            st["offset"] = new_offset
            st.pop("deferred_wakeup", None)
            st.pop("deferred_at_ms", None)
            st.pop("remember_turn", None)
            save_state(sp, st)
        elif (policy["coalesce_wakeup"] and event == "Stop" and msgs
              and not has_user_now and st.get("last_sent_role") == "assistant"):
            # Reactive wakeup（子 agent / 后台任务完成唤醒）只追加了助手续写：暂不推进 offset，留到下一轮用户提问或会话空闲合并成 1 次 add
            st.update(deferred_wakeup=True, deferred_at_ms=int(time.time() * 1000))
            save_state(sp, st)
        else:
            if policy["dedupe_remember"] and msgs:
                msgs = _dedupe_remember_msgs(st, offset, msgs)
            else:
                st.pop("remember_turn", None)
            if policy["compact"] and msgs:
                msgs = compact_eco_messages(msgs)
            if msgs:
                if allow_auto_write(policy):
                    batches = len(_split_batches(msgs))
                    res = post_messages(st["everos_session_id"], msgs)
                    record_auto_write(batches, msgs)
                    st.update(pending=True, api=version(), last_write_ms=int(time.time() * 1000), last_write_status=res,
                              writes=st.get("writes", 0) + 1, messages=st.get("messages", 0) + len(msgs),
                              last_sent_role=msgs[-1]["role"])
                    log(f"{event} add {st['everos_session_id']} +{len(msgs)} -> {res}")
            st["offset"] = new_offset
            st.pop("deferred_wakeup", None)
            st.pop("deferred_at_ms", None)
            save_state(sp, st)
        if event in ("SessionEnd", "PreCompact") and st.get("pending") and st.get("api") == "v1":
            try:
                res = flush(st["everos_session_id"], ver=st.get("api"))
                st.update(pending=False, last_flush_ms=int(time.time() * 1000), last_flush_status=res)
                save_state(sp, st)
                log(f"{event} flush {st['everos_session_id']} -> {res}")
            except Exception as exc:  # 留给 sweep 补
                log_error(f"{event} flush failed {st['everos_session_id']}", exc)
    sweep()


def write_mimo_turns(payload: dict) -> None:
    """MiMoCode Plugin session.post：轨迹已在内存，无需 transcript；v2 每轮只确认 add。"""
    ensure_writable()
    sid = str(payload.get("session_id") or "")
    if not sid:
        return
    host = "mimocode"
    cwd = str(payload.get("cwd") or "")
    title = str(payload.get("title") or "")
    msgs = messages_mimo(payload.get("trajectory") or [], host=host)
    SESS_DIR.mkdir(parents=True, exist_ok=True)
    sp = SESS_DIR / f"{sid}.json"
    with open(sp.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        st = load_state(sp)
        has_user_now = any(m.get("role") == "user" for m in msgs)
        session_has_user = bool(st.get("has_user") or st.get("messages", 0) > 0 or has_user_now)
        if msgs and not session_has_user and not st.get("pending") and not st.get("deferred_flush"):
            return
        if not st.get("everos_session_id"):
            st.update(claude_session_id=sid, host=host, cwd=cwd,
                      everos_session_id=session_name([], host, cwd, sid.removeprefix("session_"), title))
        elif st.get("prebound"):
            if st.get("writes", 0) == 0 and not st.get("pending") and not st.get("deferred_flush"):
                st["everos_session_id"] = session_name(
                    [], host, cwd or str(st.get("cwd") or ""), sid.removeprefix("session_"), title,
                )
            st.update(claude_session_id=sid, host=host, cwd=cwd or str(st.get("cwd") or ""))
            st.pop("prebound", None)
        prepare_session_version(st, sp)
        if session_has_user:
            st["has_user"] = True
        policy = write_policy()
        if msgs and policy["auto_capture"]:
            if policy["compact"]:
                msgs = compact_eco_messages(msgs)
            if msgs and allow_auto_write(policy):
                batches = len(_split_batches(msgs))
                res = post_messages(st["everos_session_id"], msgs)
                record_auto_write(batches, msgs)
                st.update(pending=True, api=version(), last_write_ms=int(time.time() * 1000), last_write_status=res,
                          writes=st.get("writes", 0) + 1, messages=st.get("messages", 0) + len(msgs),
                          last_sent_role=msgs[-1]["role"])
                log(f"mimocode add {st['everos_session_id']} +{len(msgs)} -> {res}")
        save_state(sp, st)
        if st.get("pending") and st.get("api") == "v1":
            try:
                res = flush(st["everos_session_id"], ver=st.get("api"))
                st.update(pending=False, last_flush_ms=int(time.time() * 1000), last_flush_status=res)
                save_state(sp, st)
                log(f"mimocode flush {st['everos_session_id']} -> {res}")
            except Exception as exc:
                log_error(f"mimocode flush failed {st['everos_session_id']}", exc)
    sweep()


# ---------- 兜底：补 flush 与本地记忆同步 ----------

def _frontmatter(text: str) -> tuple[dict, str]:
    meta, body = {}, text
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if m:
        body = m.group(2)
        for key in ("name", "description", "type"):
            hit = re.search(rf"^\s*{key}:\s*(.+)$", m.group(1), re.M)
            if hit:
                meta[key] = hit.group(1).strip()
    return meta, body.strip()


def sync_local_memory(limit: int | None = None) -> None:
    """Claude Code 本地记忆（~/.claude/projects/*/memory/*.md）新增或改动后同步进 EverOS。"""
    ensure_writable()
    policy = write_policy()
    if not policy["auto_capture"]:
        return
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "localmem.lock", "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        ledger = load_state(LOCALMEM_LEDGER)
        done = fails = last_ts = 0
        for f in sorted(LOCALMEM_ROOT.glob("*/memory/*.md"), key=lambda f: f.stat().st_mtime):
            if f.name == "MEMORY.md":
                continue
            key, mtime = str(f), f.stat().st_mtime
            prev = ledger.get(key, {})
            attempts = prev.get("attempts", 0) if prev.get("attempted_mtime") == mtime else 0
            if prev.get("mtime", 0) >= mtime or attempts >= 3:
                continue
            if limit is not None and done >= limit:
                break
            if not allow_auto_write(policy):
                break
            meta, body = _frontmatter(f.read_text(encoding="utf-8"))
            project = re.sub(r"^-Users-[^-]+-(GolandProjects-)?", "", f.parent.parent.name).replace("-", "_")
            note_name = meta.get("name") or f.stem
            sid = f"cc_localmem_{slug(project, 96) or 'project'}"[:128]
            # 时间戳用同步时刻并保持跨文件严格单调：同项目笔记聚合进同一 session_id，由服务端按语义边界分段
            t = max(int(time.time() * 1000), last_ts + 2)
            last_ts = t
            born = datetime.fromtimestamp(getattr(f.stat(), "st_birthtime", mtime), CST)
            dates = f"首次记录 {born:%Y-%m-%d}，最后更新 {datetime.fromtimestamp(mtime, CST):%Y-%m-%d}"
            content_body = (compact_eco_text(body, "assistant", limit=max(2400, eco_assistant_chars()))
                            if policy["compact"] else clip(body))
            msgs = [{"role": "user", "sender_id": owner(), "timestamp": t - 1,
                     "content": f"（本地 Claude 记忆 · {meta.get('type', '?')} · {project} · {note_name} · {dates}）"
                                f"{meta.get('description', note_name)}"},
                    {"role": "assistant", "sender_id": "claude_code", "timestamp": t, "content": content_body}]
            try:
                batches = len(_split_batches(msgs))
                add = post_messages(sid, msgs)
                record_auto_write(batches, msgs)
                res = "deferred"
                if version() == "v1":
                    time.sleep(1)
                    res = flush(sid)
                # mtime confirms accepted upload, not extraction or index visibility.
                ledger[key] = {"mtime": mtime, "attempted_mtime": mtime, "session": sid, "api": version(), "add": add, "flush": res,
                               "attempts": 0,
                               "synced_at": datetime.now(CST).isoformat(timespec="seconds")}
                save_state(LOCALMEM_LEDGER, ledger)
                log(f"localmem {sid} -> {add}/{res}")
                done += 1
            except Exception as exc:  # 单条超时跳过；连续 3 次失败说明网络或鉴权有问题，停手
                # 业务未完成只限制本文件版本；网络故障不消耗内容重试次数。
                ledger[key] = {**prev, "attempted_mtime": mtime, "session": sid,
                               "attempts": attempts + 1 if isinstance(exc, APIResponseError) else attempts,
                               "last_error": str(exc)[:200]}
                save_state(LOCALMEM_LEDGER, ledger)
                log_error(f"localmem failed {sid}", exc)
                done += 1
                fails += 1
                if fails >= 3:
                    break
                continue
            fails = 0


def sweep(force: bool = False) -> None:
    """补延迟合并的 wakeup 续写、补 legacy v1 flush 并同步本地记忆；v2（包括 force）由服务端或显式工具抽取。"""
    ensure_writable()
    now = time.time()
    STATE.mkdir(parents=True, exist_ok=True)
    if not force and SWEEP_MARK.exists() and now - SWEEP_MARK.stat().st_mtime < SWEEP_EVERY_MIN * 60:
        return
    SWEEP_MARK.touch()
    policy = write_policy()
    for p in sorted(SESS_DIR.glob("*.json")):
        with open(p.with_suffix(".lock"), "w") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue
            st = load_state(p)
            if st.get("identity") not in (None, _write_identity()):
                continue
            if (st.get("deferred_wakeup") and st.get("transcript_path")
                    and (force or now * 1000 - int(st.get("deferred_at_ms", 0)) >= WAKEUP_FLUSH_MS)):
                tpath = Path(str(st.get("transcript_path")))
                if tpath.is_file():
                    try:
                        offset = int(st.get("offset", 0))
                        entries, new_offset = read_new_entries(tpath, offset)
                        host = st.get("host") or "claude_code"
                        sid = str(st.get("claude_session_id") or p.stem)
                        msgs = _parse_host_entries(entries, host, sid)
                        if policy["auto_capture"] and msgs:
                            if policy["compact"]:
                                msgs = compact_eco_messages(msgs)
                            if msgs and allow_auto_write(policy):
                                batches = len(_split_batches(msgs))
                                res = post_messages(st["everos_session_id"], msgs)
                                record_auto_write(batches, msgs)
                                st.update(pending=True, api=version(), last_write_ms=int(now * 1000),
                                          last_write_status=res, writes=st.get("writes", 0) + 1,
                                          messages=st.get("messages", 0) + len(msgs),
                                          last_sent_role=msgs[-1]["role"])
                                log(f"sweep wakeup add {st['everos_session_id']} +{len(msgs)} -> {res}")
                        st["offset"] = new_offset
                        st.pop("deferred_wakeup", None)
                        st.pop("deferred_at_ms", None)
                        save_state(p, st)
                    except Exception as exc:
                        log_error(f"sweep wakeup add failed {st.get('everos_session_id')}", exc)
            idle_h = (now * 1000 - st.get("last_write_ms", 0)) / 3_600_000
            if st.get("pending") and st.get("api", "v1") == "v1" and (force or idle_h >= IDLE_FLUSH_H):
                try:
                    res = flush(st["everos_session_id"], ver=st.get("api", "v1"))
                    st.update(pending=False, last_flush_ms=int(now * 1000), last_flush_status=res)
                    save_state(p, st)
                    log(f"sweep flush {st['everos_session_id']} -> {res}")
                except Exception as exc:
                    log_error(f"sweep flush failed {st.get('everos_session_id')}", exc)
    sync_local_memory(limit=None if force else 10)


def doctor_result() -> tuple[str, bool]:
    """返回可读诊断及健康状态，供安装器用退出码判断真实结果。"""
    c = cfg()
    healthy = ready()
    config_errors = []
    try:
        mode = write_mode(c, strict=True)
    except ValueError as exc:
        healthy = False
        mode = write_mode(c)
        config_errors.append(str(exc))
    try:
        daily_cap = quota.parse_daily_budget(c, strict=True)
    except ValueError as exc:
        healthy = False
        daily_cap = quota.parse_daily_budget(c)
        config_errors.append(str(exc))
    try:
        ctx_enabled = _parse_prompt_context(c, strict=True)
    except ValueError as exc:
        healthy = False
        ctx_enabled = _parse_prompt_context(c)
        config_errors.append(str(exc))
    try:
        configured_method = _parse_prompt_method_value(c, "EVEROS_PROMPT_METHOD", strict=True)
    except ValueError as exc:
        healthy = False
        configured_method = _parse_prompt_method_value(c, "EVEROS_PROMPT_METHOD")
        config_errors.append(str(exc))
    try:
        configured_first = _parse_prompt_method_value(c, "EVEROS_PROMPT_FIRST_METHOD", strict=True)
    except ValueError as exc:
        healthy = False
        configured_first = _parse_prompt_method_value(c, "EVEROS_PROMPT_FIRST_METHOD")
        config_errors.append(str(exc))
    active_prompt_method = (configured_method or configured_first or "context") if ctx_enabled else "agentic"
    budget_note = ""
    if mode in ("eco", "full") and daily_cap > 0 and ready():
        bstat = quota.DailyBudget(STATE, c).status()
        budget_note = f"（今日自动采集 {bstat['auto_adds']}/{bstat['budget']} 批{'，已降级 curated' if bstat['downgraded'] else ''}）"
    elif mode in ("eco", "full"):
        budget_note = "（每日自动预算未限制）" if daily_cap == 0 else f"（每日自动预算 {daily_cap} 批）"
    write_label = "关" if mode == "off" else f"开（mode={mode}）{budget_note}"
    lines = [f"EVEROS_HOME   {HOME}（config.env {'存在' if (HOME / 'config.env').is_file() else '无'}）",
             f"API           {version()}{'，过渡期同时读 v1' if version() == 'v2' and read_v1() else ''}；base {c['EVEROS_API_BASE']}",
             f"user_id       {c.get('EVEROS_USER_ID') or '缺失：设置 EVEROS_USER_ID'}",
             "API key       " + ("已配置" if c.get("EVEROS_API_KEY") else
                                  "未配置，云端走网络密钥" if network_secret_mode() else
                                  "缺失：设置 EVEROS_API_KEY 或写入 config.env"),
             f"读侧注入      {'关' if c.get('EVEROS_INJECT') == '0' else '开'}；提问检索 {active_prompt_method}；写侧 {write_label}；"
             f"min_score {_num('EVEROS_MIN_SCORE', 0.3)}；每轮预算 {_num('EVEROS_RECALL_TIMEOUT', 18):.0f}s / {int(_num('EVEROS_RECALL_CHARS', 2000))} 字"]
    for err in config_errors:
        lines.append(f"配置错误      {err}")
    checks = []
    if version() == "v2" and c.get("EVEROS_USER_ID"):
        checks += [("v2 用户记忆", "/api/v2/memory/get", {"memory_type": "episode", "user_id": owner(), "page_size": 1}),
                   ("v2 做法 case", "/api/v2/memory/get", {"memory_type": "agent_case", "agent_id": agent_id(), "page_size": 1})]
    if read_v1() and c.get("EVEROS_USER_ID"):
        checks.append(("v1 旧库", "/api/v1/memories/get", {"filters": {"user_id": owner()}, "memory_type": "episodic_memory",
                                                            "page": 1, "page_size": 1}))
    for name, path, body in checks:
        try:
            t = time.time()
            out = _check_response(api(path, body, timeout=15))
            if not isinstance(out.get("data"), dict):
                raise APIResponseError("诊断读取缺少 data 结果对象")
            lines.append(f"{name:<10}  OK，共 {out['data'].get('total_count')} 条，耗时 {time.time() - t:.1f}s")
        except Exception as exc:
            healthy = False
            lines.append(f"{name:<10}  失败：{exc!r}（云端环境需放行 api.evermind.ai）")
    lines.append(f"状态目录      {STATE}（{len(list(SESS_DIR.glob('*.json')))} 个会话账本）")
    return "\n".join(lines), healthy


def doctor() -> str:
    return doctor_result()[0]
