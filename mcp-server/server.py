#!/usr/bin/env python3
"""Zero-dependency asynchronous MCP server bridging Antigravity to local Codex CLI."""

import datetime
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, TextIO, Tuple


def model_cache_ttl_sec() -> int:
    try:
        ttl = int(os.environ.get("CODEX_BRIDGE_MODEL_CACHE_TTL_SEC", "21600"))
        if ttl >= 0:
            return ttl
    except ValueError:
        pass
    return 21600


CODEX_BIN = os.environ.get("CODEX_BIN") or shutil.which("codex") or os.path.expanduser("~/.local/bin/codex")
CODEX_HOME = Path(os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex")))
DEFAULT_MODEL_STRATEGY = os.environ.get("CODEX_BRIDGE_MODEL_STRATEGY", "latest").strip() or "latest"
DEFAULT_REASONING_EFFORT = os.environ.get("CODEX_BRIDGE_DEFAULT_REASONING_EFFORT", "high").strip()
MODEL_CACHE_TTL_SEC = model_cache_ttl_sec()
MODEL_REFRESH_TIMEOUT_SEC = 15
MODEL_REFRESH_MIN_INTERVAL_SEC = 300
AUTO_MODELS = ("latest", "auto")
TASK_TYPES = ("auto", "coding", "design", "verification", "review")
DESIGN_PROMPT = re.compile(
    r"架构设计|技术方案|方案评审|根因|跨模块|验收|验证|审查|评审|\b(design|architecture|root\s+cause|verify|verification|audit|review)\b",
    re.IGNORECASE,
)
MODEL_SLUG = re.compile(r"^gpt-(\d+)(?:\.(\d+))?-([a-z0-9_-]+)$", re.IGNORECASE)
ROUTING_FIELDS = {
    "model": 120, "model_source": 64, "task_type": 40, "reasoning_effort": 40,
    "reasoning_effort_source": 64, "models_cache_fetched_at": 48,
}
STATE_DIR = Path(
    os.environ.get(
        "CODEX_BRIDGE_STATE_DIR",
        os.path.expanduser("~/.local/share/codex-bridge-mcp/jobs"),
    )
)
MONITOR_APP_URI = "ui://codex-bridge/monitor.html"
MONITOR_APP_MIME = "text/html;profile=mcp-app"
DEFAULT_APP_HTML_PATH = Path(__file__).resolve().parent / "monitor.html"
MAX_APP_HTML_BYTES = 10 * 1024 * 1024
MONITOR_TABS = ("timeline", "prompt", "result", "diff", "logs")
MONITOR_STATUSES = ("all", "running", "completed", "failed", "cancelled")

VALID_SANDBOXES = {"read-only", "workspace-write", "danger-full-access"}
EXTRA_PATH_DIRS = [
    os.path.expanduser("~/.local/bin"),
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
]

STDOUT_LOCK = threading.Lock()
JOB_META_LOCK = threading.Lock()
ACTIVE_PROCS_LOCK = threading.Lock()
ACTIVE_PROCS: Dict[str, subprocess.Popen] = {}
_refresh_lock = threading.Lock()
_refresh_in_flight = False
_last_refresh_attempt_ts: Optional[float] = None


class ToolError(Exception):
    """Expected operational error returned cleanly to MCP callers."""


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def utc_now_ts() -> float:
    return time.time()


def build_subprocess_env() -> Dict[str, str]:
    env = os.environ.copy()
    current_path = env.get("PATH", "")
    parts = [p for p in current_path.split(os.pathsep) if p]
    for extra in EXTRA_PATH_DIRS:
        if extra not in parts:
            parts.insert(0, extra)
    env["PATH"] = os.pathsep.join(parts)
    return env


class ModelsCache(NamedTuple):
    models: List[Dict[str, Any]]
    fetched_at: str
    timestamp: float


def read_models_cache() -> Optional[ModelsCache]:
    try:
        with (CODEX_HOME / "models_cache.json").open(encoding="utf-8") as stream:
            data = json.load(stream)
            if not isinstance(data, dict) or not isinstance(data.get("models"), list):
                return None
            fetched_at = data.get("fetched_at")
            try:
                if not isinstance(fetched_at, str):
                    raise ValueError
                # Python 3.9 expects +00:00 and either 3 or 6 fractional digits.
                stamp = re.sub(r"\.(\d+)(?=Z$|\+00:00$)", lambda m: "." + m[1][:6].ljust(6, "0"), fetched_at)
                parsed = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    raise ValueError
                timestamp = parsed.timestamp()
            except (ValueError, OverflowError, OSError):
                timestamp = os.fstat(stream.fileno()).st_mtime
                fetched_at = datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).isoformat()
        models = [item for item in data["models"] if isinstance(item, dict)]
        return ModelsCache(models, fetched_at, timestamp)
    except (OSError, ValueError, OverflowError, RecursionError):
        return None


def _refresh_models_cache() -> None:
    global _refresh_in_flight
    try:
        subprocess.run(
            [CODEX_BIN, "debug", "models"], env=build_subprocess_env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=MODEL_REFRESH_TIMEOUT_SEC,
        )
    except Exception:
        pass
    finally:
        with _refresh_lock:
            _refresh_in_flight = False


def maybe_refresh_models_cache_async() -> Optional[ModelsCache]:
    """Use one snapshot for this dispatch. Only later dispatches see refresh results."""
    global _refresh_in_flight, _last_refresh_attempt_ts
    cache = read_models_cache()
    if not MODEL_CACHE_TTL_SEC or (cache and utc_now_ts() - cache.timestamp <= MODEL_CACHE_TTL_SEC):
        return cache

    with _refresh_lock:
        now = time.monotonic()
        if _refresh_in_flight or (
            _last_refresh_attempt_ts is not None and now - _last_refresh_attempt_ts < MODEL_REFRESH_MIN_INTERVAL_SEC
        ):
            return cache
        _refresh_in_flight = True
        _last_refresh_attempt_ts = now
    try:
        threading.Thread(target=_refresh_models_cache, name="models-refresh", daemon=True).start()
    except Exception:
        with _refresh_lock:
            _refresh_in_flight = False
    return cache


def resolve_task_type(task_type: Any, mode: str, sandbox: str, prompt: str) -> str:
    if task_type not in TASK_TYPES:
        raise ToolError(f"Invalid task_type {task_type!r}. Must be one of: {TASK_TYPES}")
    if task_type != "auto":
        return task_type
    if mode == "review":
        return "review"
    if sandbox == "read-only":
        return "verification"
    return "design" if DESIGN_PROMPT.search(prompt) else "coding"


def model_priority(item: Dict[str, Any]) -> int:
    try:
        return int(item.get("priority", 999999))
    except (ValueError, TypeError, OverflowError):
        return 999999


def latest_model(
    models: List[Dict[str, Any]], preferred_family: str
) -> Tuple[Optional[Dict[str, Any]], str]:
    public = [
        m for m in models
        if m.get("visibility") == "list" and m.get("supported_in_api") is True
        and m.get("upgrade") is None and isinstance(m.get("slug"), str) and m["slug"].strip()
    ]
    parsed = []
    for item in public:
        match = MODEL_SLUG.fullmatch(item["slug"])
        if match:
            try:
                version = (int(match[1]), int(match[2] or 0))
            except ValueError:
                continue
            parsed.append((version, match[3].lower(), item))
    if not parsed:
        if public:
            return min(public, key=model_priority), "models_cache_priority_fallback"
        return None, "codex_config_fallback"

    latest_gen = max(version for version, _, _ in parsed)
    same_gen = [(family, item) for version, family, item in parsed if version == latest_gen]
    family, selected = min(same_gen, key=lambda pair: (pair[0] != preferred_family, model_priority(pair[1])))
    if family == preferred_family:
        return selected, f"models_cache_latest_gen_{preferred_family}"
    return selected, "models_cache_latest_gen_fallback"


def resolve_effort(
    requested: Optional[str], mode: str, model: Dict[str, Any]
) -> Tuple[Optional[str], str]:
    if requested is None and mode == "resume":
        return None, "session_inherited"
    candidate = requested.strip() if requested is not None else DEFAULT_REASONING_EFFORT
    if not candidate or candidate.lower() == "config":
        return None, "codex_config"
    levels = model.get("supported_reasoning_levels")
    if isinstance(levels, list) and not any(
        isinstance(level, dict) and level.get("effort") == candidate for level in levels
    ):
        default = model.get("default_reasoning_level")
        if isinstance(default, str) and default.strip():
            return default.strip(), "model_default_fallback"
        return None, "codex_config_fallback"
    if requested is not None:
        return candidate, "explicit"
    return candidate, "default_high" if candidate == "high" else "env_default"


def resolve_model_and_effort(args: Dict[str, Any], mode: str, sandbox: str) -> Dict[str, Any]:
    task_type = resolve_task_type(args.get("task_type", "auto"), mode, sandbox, args.get("prompt") or "")
    for name in ("model", "reasoning_effort"):
        if name in args and not isinstance(args[name], str):
            raise ToolError(f"Parameter '{name}' must be a string when provided.")
    cache = maybe_refresh_models_cache_async()
    models = cache.models if cache else []
    requested = args.get("model", "").strip()
    strategy = DEFAULT_MODEL_STRATEGY.lower()
    selected = None
    if requested and requested.lower() not in AUTO_MODELS:
        model, source = requested, "explicit"
    elif mode == "resume" and not requested:
        model, source = None, "session_inherited"
    elif requested.lower() in AUTO_MODELS or strategy in AUTO_MODELS:
        selected, source = latest_model(models, "sol" if task_type == "coding" else "astra")
        model = selected["slug"] if selected else None
    elif strategy == "config":
        model, source = None, "codex_config"
    else:
        model, source = DEFAULT_MODEL_STRATEGY, "env_override"

    if model and selected is None:
        selected = next((m for m in models if m.get("slug") == model), None)
    effort, effort_source = resolve_effort(args.get("reasoning_effort"), mode, selected or {})
    return {
        "model": model, "model_source": source, "task_type": task_type,
        "reasoning_effort": effort, "reasoning_effort_source": effort_source,
        "models_cache_fetched_at": cache.fetched_at if cache else None,
    }


def routing_metadata(meta: Dict[str, Any]) -> Dict[str, Any]:
    return {key: meta.get(key) for key in ROUTING_FIELDS}


def ensure_state_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def read_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def is_git_repo(cwd: Path) -> bool:
    cur = cwd.resolve()
    for parent in [cur, *cur.parents]:
        if (parent / ".git").exists():
            return True
    return False


def is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def extract_session_id_from_event(ev: Any) -> Optional[str]:
    if not isinstance(ev, dict):
        return None
    for key in ("thread_id", "session_id", "conversation_id"):
        val = ev.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for container_key in ("thread", "session", "payload", "data", "item"):
        sub = ev.get(container_key)
        if isinstance(sub, dict):
            for key in ("id", "thread_id", "session_id"):
                val = sub.get(key)
                if isinstance(val, str) and val.strip():
                    ev_type = str(ev.get("type", "")).lower()
                    if container_key in ("thread", "session") or "thread" in ev_type or "session" in ev_type:
                        return val.strip()
    return None


def extract_usage_from_event(ev: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(ev, dict):
        return None
    if isinstance(ev.get("usage"), dict):
        return ev["usage"]
    for key in ("payload", "data", "turn"):
        sub = ev.get(key)
        if isinstance(sub, dict) and isinstance(sub.get("usage"), dict):
            return sub["usage"]
    return None


def extract_agent_message_from_event(ev: Any) -> Optional[str]:
    if not isinstance(ev, dict):
        return None
    ev_type = str(ev.get("type", "")).lower()
    item = ev.get("item")
    if isinstance(item, dict):
        item_type = str(item.get("type", "")).lower()
        if item_type in ("agent_message", "assistant_message", "message"):
            text = item.get("text") or item.get("content")
            if isinstance(text, str) and text.strip():
                return text
    if ev_type in ("agent_message", "assistant_message", "turn.completed", "message"):
        for key in ("last_agent_message", "message", "text", "output"):
            val = ev.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return None


def summarize_event(ev: Any) -> Dict[str, Any]:
    if not isinstance(ev, dict):
        return {"raw": str(ev)[:240]}
    summary: Dict[str, Any] = {}
    if "type" in ev:
        summary["type"] = ev["type"]
    sid = extract_session_id_from_event(ev)
    if sid:
        summary["session_id"] = sid
    item = ev.get("item")
    if isinstance(item, dict):
        if "type" in item:
            summary["item_type"] = item["type"]
        if "command" in item:
            summary["command"] = str(item["command"])[:160]
        if "status" in item:
            summary["status"] = item["status"]
        text = item.get("text")
        if isinstance(text, str) and text.strip():
            summary["text_preview"] = text.strip()[:200]
    usage = extract_usage_from_event(ev)
    if usage:
        summary["usage"] = usage
    if "error" in ev:
        summary["error"] = str(ev["error"])[:240]
    if not summary:
        summary["keys"] = list(ev.keys())[:8]
    return summary


def parse_events_file(events_path: Path, tail_n: int = 10) -> Dict[str, Any]:
    session_id: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None
    last_agent_message: Optional[str] = None
    has_turn_completed = False
    event_count = 0
    recent: List[Dict[str, Any]] = []

    if not events_path.exists():
        return {
            "session_id": None,
            "usage": None,
            "last_agent_message": None,
            "has_turn_completed": False,
            "event_count": 0,
            "recent_events": [],
        }

    try:
        with open(events_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                event_count += 1
                try:
                    ev = json.loads(stripped)
                except Exception:
                    if tail_n > 0:
                        recent.append({"raw": stripped[:240]})
                        if len(recent) > tail_n:
                            recent.pop(0)
                    continue

                sid = extract_session_id_from_event(ev)
                if sid:
                    session_id = sid
                u = extract_usage_from_event(ev)
                if u:
                    usage = u
                msg = extract_agent_message_from_event(ev)
                if msg:
                    last_agent_message = msg
                if str(ev.get("type", "")).lower() in ("turn.completed", "task_complete", "completed"):
                    has_turn_completed = True

                if tail_n > 0:
                    recent.append(summarize_event(ev))
                    if len(recent) > tail_n:
                        recent.pop(0)
    except Exception as exc:
        print(f"[codex-bridge] failed to parse events {events_path}: {exc}", file=sys.stderr)

    return {
        "session_id": session_id,
        "usage": usage,
        "last_agent_message": last_agent_message,
        "has_turn_completed": has_turn_completed,
        "event_count": event_count,
        "recent_events": recent,
    }


def read_tail_lines(path: Path, max_lines: int = 20) -> str:
    if not path.exists():
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "".join(lines[-max_lines:]).strip()
    except Exception:
        return ""


def job_dir_for(job_id: str) -> Path:
    if not job_id or "/" in job_id or "\\" in job_id or ".." in job_id:
        raise ToolError(f"Invalid job_id: {job_id!r}")
    return STATE_DIR / job_id


def reconcile_job_meta(job_dir: Path) -> Optional[Dict[str, Any]]:
    meta_path = job_dir / "meta.json"
    with JOB_META_LOCK:
        meta = read_json(meta_path)
        if not meta:
            return None
        job_id = meta.get("job_id")
        if meta.get("status") == "running":
            with ACTIVE_PROCS_LOCK:
                proc = ACTIVE_PROCS.get(str(job_id))
            alive = False
            if proc is not None:
                alive = proc.poll() is None
            else:
                alive = is_pid_alive(meta.get("pid"))

            if not alive:
                parsed = parse_events_file(job_dir / "events.jsonl", tail_n=0)
                last_msg_path = job_dir / "last_message.md"
                has_msg = last_msg_path.exists() and last_msg_path.stat().st_size > 0
                if parsed["session_id"] and not meta.get("codex_session_id"):
                    meta["codex_session_id"] = parsed["session_id"]
                if parsed["usage"]:
                    meta["usage"] = parsed["usage"]
                if meta.get("status") != "cancelled":
                    if proc is not None and proc.returncode is not None:
                        meta["exit_code"] = proc.returncode
                        meta["status"] = "completed" if proc.returncode == 0 else "failed"
                    else:
                        meta["status"] = (
                            "completed"
                            if (parsed["has_turn_completed"] or has_msg)
                            else "failed"
                        )
                if not meta.get("finished_at"):
                    meta["finished_at"] = utc_now_iso()
                    meta["finished_ts"] = utc_now_ts()
                atomic_write_json(meta_path, meta)
        return meta


def list_all_job_metas() -> List[Dict[str, Any]]:
    ensure_state_dir()
    metas: List[Dict[str, Any]] = []
    for entry in STATE_DIR.iterdir():
        if not entry.is_dir():
            continue
        meta = reconcile_job_meta(entry)
        if meta:
            metas.append(meta)
    metas.sort(key=lambda m: float(m.get("created_ts") or 0.0), reverse=True)
    return metas


def get_codex_sqlite_ro() -> Optional[sqlite3.Connection]:
    db_path = CODEX_HOME / "state_5.sqlite"
    if not db_path.exists():
        return None
    uri = f"file:{db_path.as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=2.0)


def lookup_sessions_runtime_info(
    session_ids: List[str],
) -> Dict[str, Tuple[Optional[str], Optional[str]]]:
    ids = list(dict.fromkeys(sid for sid in session_ids if isinstance(sid, str) and sid.strip()))
    if not ids:
        return {}
    conn = None
    try:
        conn = get_codex_sqlite_ro()
        if conn is None:
            return {}
        conn.row_factory = sqlite3.Row
        placeholders = ", ".join("?" for _ in ids)
        rows = conn.execute(f"SELECT id, model, reasoning_effort FROM threads WHERE id IN ({placeholders})", ids)
        return {str(row["id"]): (row["model"] or None, row["reasoning_effort"] or None) for row in rows}
    except Exception:
        return {}
    finally:
        if conn is not None:
            conn.close()


def lookup_session_cwd(session_id: str) -> Optional[str]:
    try:
        conn = get_codex_sqlite_ro()
    except Exception:
        return None
    if conn is None:
        return None
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT cwd FROM threads WHERE id = ? OR name = ? ORDER BY updated_at DESC LIMIT 1",
            (session_id, session_id),
        ).fetchone()
        if row and row["cwd"]:
            return str(row["cwd"])
    except Exception:
        return None
    finally:
        conn.close()
    return None


def tool_codex_list_sessions(args: Dict[str, Any]) -> Dict[str, Any]:
    query = str(args.get("query") or "").strip().lower()
    cwd_filter = str(args.get("cwd") or "").strip()
    pinned_only = bool(args.get("pinned_only", False))
    include_archived = bool(args.get("include_archived", False))
    try:
        limit = int(args.get("limit", 20))
    except Exception:
        limit = 20
    limit = min(max(limit, 1), 100)

    sessions: List[Dict[str, Any]] = []
    source_used = "state_5.sqlite"

    try:
        conn = get_codex_sqlite_ro()
        if conn is None:
            raise FileNotFoundError("state_5.sqlite not found")
        try:
            conn.row_factory = sqlite3.Row
            where_clauses = []
            params: List[Any] = []
            if not include_archived:
                where_clauses.append("archived = 0")
            if pinned_only:
                where_clauses.append("is_pinned = 1")
            if cwd_filter:
                where_clauses.append("cwd LIKE ?")
                params.append(f"%{cwd_filter}%")
            if query:
                where_clauses.append(
                    "(LOWER(id) LIKE ? OR LOWER(COALESCE(title, '')) LIKE ? "
                    "OR LOWER(COALESCE(name, '')) LIKE ? OR LOWER(COALESCE(preview, '')) LIKE ? "
                    "OR LOWER(cwd) LIKE ?)"
                )
                like_q = f"%{query}%"
                params.extend([like_q, like_q, like_q, like_q, like_q])

            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
            sql = (
                "SELECT id, title, name, cwd, is_pinned, archived, git_branch, "
                "model, reasoning_effort, updated_at, recency_at, preview "
                f"FROM threads {where_sql} "
                "ORDER BY is_pinned DESC, COALESCE(NULLIF(recency_at, 0), updated_at) DESC "
                "LIMIT ?"
            )
            params.append(limit)
            rows = conn.execute(sql, params).fetchall()
            for r in rows:
                sessions.append(
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "title": r["title"],
                        "cwd": r["cwd"],
                        "is_pinned": bool(r["is_pinned"]),
                        "archived": bool(r["archived"]),
                        "git_branch": r["git_branch"],
                        "model": r["model"],
                        "reasoning_effort": r["reasoning_effort"],
                        "updated_at": r["updated_at"],
                        "recency_at": r["recency_at"],
                        "preview": (r["preview"] or "")[:240],
                    }
                )
        finally:
            conn.close()
    except Exception as sqlite_exc:
        source_used = "session_index.jsonl"
        index_path = CODEX_HOME / "session_index.jsonl"
        if not index_path.exists():
            raise ToolError(
                f"Failed to read Codex sessions from SQLite ({sqlite_exc}) and {index_path} does not exist."
            )
        entries: List[Dict[str, Any]] = []
        with open(index_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    d = json.loads(s)
                except Exception:
                    continue
                sid = str(d.get("id") or "")
                tname = str(d.get("thread_name") or "")
                if query and query not in sid.lower() and query not in tname.lower():
                    continue
                entries.append(
                    {
                        "id": sid,
                        "title": tname,
                        "updated_at": d.get("updated_at"),
                    }
                )
        entries.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        sessions = entries[:limit]

    return {
        "source": source_used,
        "count": len(sessions),
        "sessions": sessions,
    }


def validate_cwd(cwd_raw: Any) -> Path:
    if not cwd_raw or not isinstance(cwd_raw, str):
        raise ToolError("Parameter 'cwd' is required and must be a non-empty directory path.")
    cwd = Path(os.path.expanduser(cwd_raw)).resolve()
    if not cwd.exists() or not cwd.is_dir():
        raise ToolError(f"Working directory does not exist or is not a directory: {cwd}")
    return cwd


def validate_sandbox(sandbox_raw: Any) -> str:
    sandbox = str(sandbox_raw or "workspace-write")
    if sandbox not in VALID_SANDBOXES:
        raise ToolError(
            f"Invalid sandbox {sandbox!r}. Must be one of: {sorted(VALID_SANDBOXES)}"
        )
    return sandbox


def check_conflict_guards(
    cwd: Path,
    sandbox: str,
    worktree: bool,
    allow_concurrent_cwd: bool,
    target_session_id: Optional[str] = None,
) -> None:
    running_jobs = [m for m in list_all_job_metas() if m.get("status") == "running"]
    cwd_str = str(cwd)

    if target_session_id:
        for job in running_jobs:
            if target_session_id in (
                job.get("target_session_id"),
                job.get("codex_session_id"),
            ):
                raise ToolError(
                    f"Session {target_session_id} already has a running codex-bridge job "
                    f"({job.get('job_id')}). Wait for it to finish or cancel it first."
                )

    if sandbox != "read-only" and not worktree and not allow_concurrent_cwd:
        for job in running_jobs:
            if (
                job.get("cwd") == cwd_str
                and job.get("sandbox") != "read-only"
                and not job.get("worktree")
            ):
                raise ToolError(
                    f"Another writable job ({job.get('job_id')}) is already running in {cwd_str}. "
                    "Wait for it, set worktree=true, use sandbox='read-only', or pass allow_concurrent_cwd=true."
                )


def append_images(cmd: List[str], images: Any) -> None:
    if not images:
        return
    if not isinstance(images, list):
        raise ToolError("Parameter 'images' must be an array of file paths.")
    for img in images:
        img_path = Path(os.path.expanduser(str(img))).resolve()
        if not img_path.exists():
            raise ToolError(f"Image file does not exist: {img_path}")
        cmd.extend(["-i", str(img_path)])


def tool_codex_submit(args: Dict[str, Any]) -> Dict[str, Any]:
    prompt = args.get("prompt")
    if not prompt or not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("Parameter 'prompt' is required and must be non-empty.")

    cwd = validate_cwd(args.get("cwd"))
    sandbox = validate_sandbox(args.get("sandbox", "workspace-write"))
    worktree = bool(args.get("worktree", False))
    allow_concurrent_cwd = bool(args.get("allow_concurrent_cwd", False))
    profile = args.get("profile")
    images = args.get("images")
    ephemeral = bool(args.get("ephemeral", False))
    skip_git_repo_check = bool(args.get("skip_git_repo_check", False))

    check_conflict_guards(cwd, sandbox, worktree, allow_concurrent_cwd)

    def append_args(cmd: List[str]) -> None:
        if worktree:
            cmd.append("--worktree")
        if ephemeral:
            cmd.append("--ephemeral")
        if skip_git_repo_check or (not worktree and not is_git_repo(cwd)):
            cmd.append("--skip-git-repo-check")
        append_images(cmd, images)
        cmd.append("-")

    return launch_with_builder(
        args=args,
        mode="exec",
        cwd=cwd,
        sandbox=sandbox,
        worktree=worktree,
        prompt_text=prompt,
        append_args=append_args,
        extra_meta={"profile": profile},
    )


def build_exec_command(
    args: Dict[str, Any], mode: str, cwd: Path, sandbox: str, last_msg_path: Path, routing: Dict[str, Any]
) -> List[str]:
    cmd = [CODEX_BIN]
    if routing["reasoning_effort"]:
        cmd.extend(["-c", f'model_reasoning_effort={json.dumps(routing["reasoning_effort"])}'])
    cmd.extend(["-C", str(cwd), "-s", sandbox, "-a", "never"])
    if mode == "exec":
        if args.get("profile"):
            cmd.extend(["-p", str(args["profile"])])
        add_dirs = args.get("add_dirs") or []
        if not isinstance(add_dirs, list):
            raise ToolError("Parameter 'add_dirs' must be an array of directory paths.")
        for directory in add_dirs:
            cmd.extend(["--add-dir", str(validate_cwd(str(directory)))])
    cmd.append("exec")
    if mode != "exec":
        cmd.append(mode)
    cmd.extend(["--json", "-o", str(last_msg_path)])
    if routing["model"]:
        cmd.extend(["-m", routing["model"]])
    return cmd


def launch_with_builder(
    args: Dict[str, Any],
    mode: str,
    cwd: Path,
    sandbox: str,
    worktree: bool,
    prompt_text: Optional[str],
    append_args: Callable[[List[str]], None],
    extra_meta: Dict[str, Any],
) -> Dict[str, Any]:
    routing = resolve_model_and_effort(args, mode, sandbox)
    extra_meta = {**extra_meta, **routing}
    ensure_state_dir()
    job_id = f"codex-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    job_dir = STATE_DIR / job_id
    last_msg_path = job_dir / "last_message.md"
    cmd = build_exec_command(args, mode, cwd, sandbox, last_msg_path, routing)
    append_args(cmd)
    job_dir.mkdir(parents=True, exist_ok=True)

    prompt_path = job_dir / "prompt.md"
    events_path = job_dir / "events.jsonl"
    stderr_path = job_dir / "stderr.log"
    meta_path = job_dir / "meta.json"

    prompt_path.write_text(prompt_text or "", encoding="utf-8")

    events_file = open(events_path, "wb")
    stderr_file = open(stderr_path, "wb")

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=build_subprocess_env(),
            stdin=subprocess.PIPE if prompt_text is not None else subprocess.DEVNULL,
            stdout=events_file,
            stderr=stderr_file,
            start_new_session=True,
        )
    except Exception as exc:
        events_file.close()
        stderr_file.close()
        raise ToolError(f"Failed to launch Codex CLI ({CODEX_BIN}): {exc}")

    events_file.close()
    stderr_file.close()

    if prompt_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(prompt_text.encode("utf-8"))
            proc.stdin.flush()
        except BrokenPipeError:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    created_iso = utc_now_iso()
    created_ts = utc_now_ts()
    meta: Dict[str, Any] = {
        "job_id": job_id,
        "mode": mode,
        "status": "running",
        "pid": proc.pid,
        "cwd": str(cwd),
        "sandbox": sandbox,
        "worktree": worktree,
        "command": cmd,
        "created_at": created_iso,
        "created_ts": created_ts,
        "finished_at": None,
        "finished_ts": None,
        "exit_code": None,
        "codex_session_id": None,
        "usage": None,
        "artifacts": {
            "job_dir": str(job_dir),
            "prompt": str(prompt_path),
            "events": str(events_path),
            "stderr": str(stderr_path),
            "last_message": str(last_msg_path),
        },
    }
    meta.update(extra_meta)

    with JOB_META_LOCK:
        atomic_write_json(meta_path, meta)

    with ACTIVE_PROCS_LOCK:
        ACTIVE_PROCS[job_id] = proc

    def watcher() -> None:
        rc = proc.wait()
        parsed = parse_events_file(events_path, tail_n=0)
        with JOB_META_LOCK:
            current = read_json(meta_path) or meta
            if current.get("status") != "cancelled":
                current["status"] = "completed" if rc == 0 else "failed"
            current["exit_code"] = rc
            current["finished_at"] = utc_now_iso()
            current["finished_ts"] = utc_now_ts()
            if parsed["session_id"]:
                current["codex_session_id"] = parsed["session_id"]
            if parsed["usage"]:
                current["usage"] = parsed["usage"]
            atomic_write_json(meta_path, current)
        with ACTIVE_PROCS_LOCK:
            ACTIVE_PROCS.pop(job_id, None)

    t = threading.Thread(target=watcher, name=f"watcher-{job_id}", daemon=True)
    t.start()

    return {
        "job_id": job_id,
        "status": "running",
        "mode": mode,
        "pid": proc.pid,
        "cwd": str(cwd),
        "sandbox": sandbox,
        "worktree": worktree,
        "job_dir": str(job_dir),
        **routing,
    }


def resolve_cwd_for_session(args: Dict[str, Any], session_id: str) -> Path:
    if args.get("cwd"):
        return validate_cwd(args.get("cwd"))
    found = lookup_session_cwd(session_id)
    if not found:
        raise ToolError(
            f"Could not find cwd for session {session_id!r} in state_5.sqlite; please pass 'cwd' explicitly."
        )
    return validate_cwd(found)


def tool_codex_resume(args: Dict[str, Any]) -> Dict[str, Any]:
    session_id = str(args.get("session_id") or "").strip()
    if not session_id:
        raise ToolError("Parameter 'session_id' is required.")
    prompt = args.get("prompt")
    if not prompt or not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("Parameter 'prompt' is required and must be non-empty.")

    cwd = resolve_cwd_for_session(args, session_id)
    sandbox = validate_sandbox(args.get("sandbox", "workspace-write"))
    worktree = bool(args.get("worktree", False))
    allow_concurrent_cwd = bool(args.get("allow_concurrent_cwd", False))
    images = args.get("images")
    skip_git_repo_check = bool(args.get("skip_git_repo_check", False))

    check_conflict_guards(
        cwd,
        sandbox,
        worktree,
        allow_concurrent_cwd,
        target_session_id=session_id,
    )

    def append_args(cmd: List[str]) -> None:
        if worktree:
            cmd.append("--worktree")
        if skip_git_repo_check or (not worktree and not is_git_repo(cwd)):
            cmd.append("--skip-git-repo-check")
        append_images(cmd, images)
        cmd.extend([session_id, "-"])

    return launch_with_builder(
        args=args,
        mode="resume",
        cwd=cwd,
        sandbox=sandbox,
        worktree=worktree,
        prompt_text=prompt,
        append_args=append_args,
        extra_meta={"target_session_id": session_id},
    )


def tool_codex_fork(args: Dict[str, Any]) -> Dict[str, Any]:
    session_id = str(args.get("session_id") or "").strip()
    if not session_id:
        raise ToolError("Parameter 'session_id' is required.")
    prompt = args.get("prompt")
    if not prompt or not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("Parameter 'prompt' is required and must be non-empty.")

    cwd = resolve_cwd_for_session(args, session_id)
    sandbox = validate_sandbox(args.get("sandbox", "workspace-write"))
    worktree = bool(args.get("worktree", False))
    allow_concurrent_cwd = bool(args.get("allow_concurrent_cwd", False))
    images = args.get("images")
    skip_git_repo_check = bool(args.get("skip_git_repo_check", False))

    check_conflict_guards(cwd, sandbox, worktree, allow_concurrent_cwd)

    def append_args(cmd: List[str]) -> None:
        if worktree:
            cmd.append("--worktree")
        if skip_git_repo_check or (not worktree and not is_git_repo(cwd)):
            cmd.append("--skip-git-repo-check")
        append_images(cmd, images)
        cmd.extend([session_id, "-"])

    return launch_with_builder(
        args=args,
        mode="fork",
        cwd=cwd,
        sandbox=sandbox,
        worktree=worktree,
        prompt_text=prompt,
        append_args=append_args,
        extra_meta={"parent_session_id": session_id},
    )


def tool_codex_review(args: Dict[str, Any]) -> Dict[str, Any]:
    cwd = validate_cwd(args.get("cwd"))
    base = args.get("base")
    commit = args.get("commit")
    uncommitted = bool(args.get("uncommitted", True))
    prompt = args.get("prompt")

    if prompt is not None and not isinstance(prompt, str):
        raise ToolError("Parameter 'prompt' must be a string when provided.")
    prompt_text = prompt if (prompt and prompt.strip()) else None

    def append_args(cmd: List[str]) -> None:
        if base:
            cmd.extend(["--base", str(base)])
        elif commit:
            cmd.extend(["--commit", str(commit)])
        elif uncommitted:
            cmd.append("--uncommitted")
        if not is_git_repo(cwd):
            cmd.append("--skip-git-repo-check")
        if prompt_text is not None:
            cmd.append("-")

    return launch_with_builder(
        args=args,
        mode="review",
        cwd=cwd,
        sandbox="read-only",
        worktree=False,
        prompt_text=prompt_text,
        append_args=append_args,
        extra_meta={"base": base, "commit": commit},
    )


def tool_codex_job_status(args: Dict[str, Any]) -> Dict[str, Any]:
    job_id = str(args.get("job_id") or "").strip()
    job_dir = job_dir_for(job_id)
    meta = reconcile_job_meta(job_dir)
    if not meta:
        raise ToolError(f"Job not found: {job_id}")

    try:
        tail_events = int(args.get("tail_events", 10))
    except Exception:
        tail_events = 10
    tail_events = min(max(tail_events, 0), 50)

    parsed = parse_events_file(job_dir / "events.jsonl", tail_n=tail_events)
    if parsed["session_id"] and not meta.get("codex_session_id"):
        meta["codex_session_id"] = parsed["session_id"]
    if parsed["usage"] and not meta.get("usage"):
        meta["usage"] = parsed["usage"]

    end_ts = float(meta.get("finished_ts") or utc_now_ts())
    start_ts = float(meta.get("created_ts") or end_ts)
    elapsed = round(max(0.0, end_ts - start_ts), 2)

    return {
        "job_id": meta["job_id"],
        "mode": meta.get("mode"),
        "status": meta.get("status"),
        "exit_code": meta.get("exit_code"),
        "pid": meta.get("pid"),
        "cwd": meta.get("cwd"),
        "sandbox": meta.get("sandbox"),
        "worktree": meta.get("worktree"),
        "created_at": meta.get("created_at"),
        "finished_at": meta.get("finished_at"),
        "elapsed_seconds": elapsed,
        "codex_session_id": meta.get("codex_session_id"),
        "usage": meta.get("usage"),
        "event_count": parsed["event_count"],
        "recent_events": parsed["recent_events"],
        "stderr_tail": read_tail_lines(job_dir / "stderr.log", max_lines=20),
        **routing_metadata(meta),
    }


def collect_git_summary(cwd_str: str) -> Optional[Dict[str, str]]:
    cwd = Path(cwd_str)
    if not cwd.exists() or not is_git_repo(cwd):
        return None
    env = build_subprocess_env()
    out: Dict[str, str] = {}
    for key, git_args in (
        ("status_short", ["git", "-C", str(cwd), "status", "--short"]),
        ("diff_stat", ["git", "-C", str(cwd), "diff", "--stat"]),
    ):
        try:
            res = subprocess.run(
                git_args,
                capture_output=True,
                text=True,
                timeout=5,
                env=env,
            )
            out[key] = res.stdout.strip()
        except Exception as exc:
            out[key] = f"(git check error: {exc})"
    return out


def tool_codex_job_result(args: Dict[str, Any]) -> Dict[str, Any]:
    job_id = str(args.get("job_id") or "").strip()
    include_git_diff = bool(args.get("include_git_diff", True))
    job_dir = job_dir_for(job_id)
    meta = reconcile_job_meta(job_dir)
    if not meta:
        raise ToolError(f"Job not found: {job_id}")

    parsed = parse_events_file(job_dir / "events.jsonl", tail_n=5)
    last_msg_path = job_dir / "last_message.md"
    last_message = ""
    if last_msg_path.exists():
        last_message = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
    if not last_message and parsed["last_agent_message"]:
        last_message = parsed["last_agent_message"].strip()

    end_ts = float(meta.get("finished_ts") or utc_now_ts())
    start_ts = float(meta.get("created_ts") or end_ts)
    elapsed = round(max(0.0, end_ts - start_ts), 2)

    result: Dict[str, Any] = {
        "job_id": meta["job_id"],
        "mode": meta.get("mode"),
        "status": meta.get("status"),
        "exit_code": meta.get("exit_code"),
        "cwd": meta.get("cwd"),
        "sandbox": meta.get("sandbox"),
        "worktree": meta.get("worktree"),
        "elapsed_seconds": elapsed,
        "codex_session_id": meta.get("codex_session_id") or parsed["session_id"],
        "usage": meta.get("usage") or parsed["usage"],
        "last_message": last_message,
        "stderr_tail": read_tail_lines(job_dir / "stderr.log", max_lines=30),
        "artifacts": meta.get("artifacts", {}),
        **routing_metadata(meta),
    }

    if include_git_diff and meta.get("cwd"):
        git_info = collect_git_summary(str(meta["cwd"]))
        if git_info is not None:
            result["git"] = git_info

    return result


def tool_codex_job_cancel(args: Dict[str, Any]) -> Dict[str, Any]:
    job_id = str(args.get("job_id") or "").strip()
    job_dir = job_dir_for(job_id)
    meta = reconcile_job_meta(job_dir)
    if not meta:
        raise ToolError(f"Job not found: {job_id}")

    if meta.get("status") != "running":
        return {
            "job_id": job_id,
            "status": meta.get("status"),
            "message": f"Job is already in terminal state: {meta.get('status')}",
        }

    pid = meta.get("pid")
    with JOB_META_LOCK:
        current = read_json(job_dir / "meta.json") or meta
        current["status"] = "cancelled"
        current["finished_at"] = utc_now_iso()
        current["finished_ts"] = utc_now_ts()
        atomic_write_json(job_dir / "meta.json", current)

    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass

        deadline = time.time() + 1.5
        while time.time() < deadline:
            with ACTIVE_PROCS_LOCK:
                proc = ACTIVE_PROCS.get(job_id)
            if proc is not None and proc.poll() is not None:
                break
            if not is_pid_alive(pid):
                break
            time.sleep(0.05)

        if is_pid_alive(pid):
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass

    return {
        "job_id": job_id,
        "status": "cancelled",
        "pid": pid,
    }


def tool_codex_list_jobs(args: Dict[str, Any]) -> Dict[str, Any]:
    status_filter = args.get("status")
    try:
        limit = int(args.get("limit", 20))
    except Exception:
        limit = 20
    limit = min(max(limit, 1), 100)

    metas = list_all_job_metas()
    if status_filter:
        metas = [m for m in metas if m.get("status") == str(status_filter)]

    items = []
    for m in metas[:limit]:
        items.append(
            {
                "job_id": m.get("job_id"),
                "mode": m.get("mode"),
                "status": m.get("status"),
                "cwd": m.get("cwd"),
                "sandbox": m.get("sandbox"),
                "worktree": m.get("worktree"),
                "created_at": m.get("created_at"),
                "finished_at": m.get("finished_at"),
                "exit_code": m.get("exit_code"),
                "codex_session_id": m.get("codex_session_id"),
                "target_session_id": m.get("target_session_id"),
            }
        )
    return {"count": len(items), "jobs": items}


def read_capped_stream(stream: TextIO, max_chars: int) -> Tuple[str, bool, int]:
    chunks = []
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        if total < max_chars:
            chunks.append(chunk[: max_chars - total])
        total += len(chunk)
    return "".join(chunks), total > max_chars, total


def read_text_capped(path: Path, max_chars: int) -> Tuple[str, bool, int]:
    try:
        with path.open(encoding="utf-8", errors="replace", newline="") as stream:
            return read_capped_stream(stream, max_chars)
    except OSError:
        return "", False, 0


def read_prompt_title_and_preview(job_dir: Path) -> Tuple[str, str]:
    try:
        with (job_dir / "prompt.md").open(encoding="utf-8", errors="replace") as stream:
            first_line = next((line.strip() for line in stream if line.strip()), "")
            rest = stream.read(512) if len(first_line) < 512 else ""
    except OSError:
        return "(无提示词)", ""
    title = first_line.lstrip("#").strip()
    preview = re.sub(r"!?\[([^\]]+)\]\([^)]*\)", r"\1", f"{title[:512]}\n{rest}")
    preview = re.sub(r"(?m)^\s*#{1,6}\s+", "", preview).replace("**", "").replace("`", "")
    return title[:90] or "(无提示词)", " ".join(preview.split())[:180]


def monitor_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value[:limit].encode("utf-8", errors="replace").decode("utf-8")


def monitor_usage(value: Any) -> Optional[Dict[str, int]]:
    if not isinstance(value, dict):
        return None
    return {
        monitor_text(key, 50): count
        for key, count in list(value.items())[:24]
        if type(count) is int and 0 <= count < 2**63
    } or None


def monitor_error(value: Any, limit: int = 400) -> str:
    if isinstance(value, dict):
        value = value.get("message") or value.get("error") or value.get("code")
    return monitor_text(value, limit)


def monitor_event(event: Dict[str, Any], index: int) -> Dict[str, Any]:
    item = event.get("item")
    item = item if isinstance(item, dict) else {}
    summary: Dict[str, Any] = {"index": index, "type": monitor_text(event.get("type"), 80) or "unknown"}
    for key, value, limit in (
        ("item_type", item.get("type") or event.get("item_type"), 80),
        ("status", item.get("status") or event.get("status"), 40),
        ("command", item.get("command") or event.get("command"), 400),
        ("output_preview", item.get("aggregated_output") or item.get("output")
         or event.get("aggregated_output") or event.get("output"), 600),
        ("text", item.get("text") or event.get("text") or extract_agent_message_from_event(event), 800),
    ):
        if text := monitor_text(value, limit):
            summary[key] = text

    exit_code = item.get("exit_code", event.get("exit_code"))
    if type(exit_code) is int and -(2**31) <= exit_code < 2**31:
        summary["exit_code"] = exit_code

    changes = item.get("changes") or item.get("file_changes") or event.get("changes") or event.get("file_changes")
    if isinstance(changes, list):
        files = []
        for change in changes[:40]:
            if isinstance(change, str):
                change = {"path": change}
            if isinstance(change, dict) and (path := monitor_text(change.get("path"), 1024)):
                files.append({"path": path, "kind": monitor_text(change.get("kind") or change.get("type"), 40)})
        if files:
            summary["changes"] = files
    error = monitor_error(item.get("error") or event.get("error"))
    if not error and summary["type"] in ("error", "turn.failed"):
        error = monitor_error(event.get("message"))
    if error:
        summary["error"] = error
    if usage := monitor_usage(extract_usage_from_event(event) or item.get("usage")):
        summary["usage"] = usage
    return summary


def parse_monitor_events(events_path: Path, tail_n: int = 120) -> Dict[str, Any]:
    recent: deque = deque(maxlen=max(tail_n, 0))
    event_count = 0
    session_id = usage = last_agent_message = None
    has_turn_completed = False
    try:
        with events_path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.strip():
                    continue
                event_count += 1
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    # A running CLI may still be writing its last JSONL record.
                    continue
                if not isinstance(event, dict):
                    continue
                session_id = monitor_text(extract_session_id_from_event(event), 160) or session_id
                usage = monitor_usage(extract_usage_from_event(event)) or usage
                last_agent_message = extract_agent_message_from_event(event) or last_agent_message
                if event.get("type") in ("turn.completed", "task_complete", "completed"):
                    has_turn_completed = True
                if tail_n > 0:
                    recent.append(monitor_event(event, event_count))
    except OSError:
        pass
    return {
        "events": list(recent), "event_count": event_count, "session_id": session_id,
        "usage": usage, "last_agent_message": last_agent_message, "has_turn_completed": has_turn_completed,
    }


def collect_git_details(cwd_str: str, max_diff_chars: int = 100000) -> Dict[str, Any]:
    if not cwd_str or not Path(cwd_str).is_dir():
        return {"is_git_repo": False}

    # Keep the status read-only and prevent repository-configured diff or fsmonitor helpers.
    env = {**build_subprocess_env(), "GIT_OPTIONAL_LOCKS": "0"}
    command = ["git", "-C", cwd_str, "-c", "core.fsmonitor=false"]

    def run_git(args: List[str], limit: int) -> Tuple[int, str, bool, int]:
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace", newline="") as output:
            result = subprocess.run(command + args, stdout=output, stderr=subprocess.DEVNULL, timeout=5, env=env)
            output.seek(0)
            return (result.returncode, *read_capped_stream(output, limit))

    try:
        rc, inside, _, _ = run_git(["rev-parse", "--is-inside-work-tree"], 16)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"is_git_repo": False, "error": str(exc)[:400]}
    if rc or inside.strip() != "true":
        return {"is_git_repo": False}

    details: Dict[str, Any] = {"is_git_repo": True, "diff_patch": "", "diff_truncated": False, "diff_total_chars": 0}
    safe_diff = ["diff", "--no-ext-diff", "--no-textconv"]
    errors = []
    for key, args, limit in (
        ("branch", ["rev-parse", "--abbrev-ref", "HEAD"], 256),
        ("status_short", ["status", "--short"], 24000),
        ("diff_stat", safe_diff + ["--stat"], 16000),
        ("diff_patch", safe_diff + ["--no-color"], max_diff_chars),
    ):
        try:
            rc, output, truncated, total = run_git(args, limit)
            if rc:
                errors.append(f"{key}: git exited with {rc}")
                continue
            details[key] = output if key == "diff_patch" else output.rstrip("\r\n")
            if key == "diff_patch":
                details.update(diff_truncated=truncated, diff_total_chars=total)
            elif truncated:
                details[f"{key}_truncated"] = True
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{key}: {exc}"[:400])
    if errors:
        details["error"] = "\n".join(errors)
    return details


def monitor_elapsed(meta: Dict[str, Any]) -> float:
    end = float(meta.get("finished_ts") or utc_now_ts())
    return round(max(0.0, end - float(meta.get("created_ts") or end)), 2)


def monitor_runtime_session_id(meta: Dict[str, Any]) -> str:
    if meta.get("model") and meta.get("reasoning_effort"):
        return ""
    return monitor_text(meta.get("codex_session_id") or meta.get("target_session_id"), 160)


def monitor_job_summary(
    meta: Dict[str, Any], session_info: Optional[Tuple[Optional[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    job_id = meta["job_id"]
    job_dir = job_dir_for(job_id)
    title, preview = read_prompt_title_and_preview(job_dir)
    try:
        with (job_dir / "events.jsonl").open("rb") as stream:
            event_count = sum(bool(line.strip()) for line in stream)
    except OSError:
        event_count = 0
    summary = {
        "job_id": job_id, "status": monitor_text(meta.get("status"), 40),
        "mode": monitor_text(meta.get("mode"), 40), "created_at": monitor_text(meta.get("created_at"), 48),
        "elapsed_seconds": monitor_elapsed(meta), "cwd_name": Path(meta.get("cwd") or "").name[:180],
        "prompt_title": title, "prompt_preview": preview, "event_count": event_count,
    }
    model = monitor_text(meta.get("model") or (session_info[0] if session_info else None), 120)
    reasoning_effort = monitor_text(meta.get("reasoning_effort") or (session_info[1] if session_info else None), 40)
    task_type = monitor_text(meta.get("task_type"), 40)
    if model:
        summary["model"] = model
    if reasoning_effort:
        summary["reasoning_effort"] = reasoning_effort
    if task_type:
        summary["task_type"] = task_type
    return summary


def build_monitor_job_list(limit: int = 30, status_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    metas = [m for m in list_all_job_metas() if isinstance(m.get("job_id"), str) and m["job_id"]]
    if status_filter and status_filter != "all":
        metas = [m for m in metas if m.get("status") == status_filter]
    visible = metas[:limit]
    if visible and not any(m.get("status") == "running" for m in visible):
        running = next((m for m in metas[limit:] if m.get("status") == "running"), None)
        if running:
            visible[-1] = running
    session_ids = [monitor_runtime_session_id(meta) for meta in visible]
    runtime = lookup_sessions_runtime_info(session_ids)
    return [monitor_job_summary(meta, runtime.get(sid)) for meta, sid in zip(visible, session_ids)]


def resolve_selected_job_id(requested_job_id: Optional[str], jobs: List[Dict[str, Any]]) -> Optional[str]:
    if requested_job_id and any(job["job_id"] == requested_job_id for job in jobs):
        return requested_job_id
    return next((job["job_id"] for job in jobs if job["status"] == "running"), jobs[0]["job_id"] if jobs else None)


def monitor_selection(args: Dict[str, Any], limit: int, status: str) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    jobs = build_monitor_job_list(limit, status)
    requested = args.get("job_id")
    if requested is not None and not isinstance(requested, str):
        raise ToolError("job_id must be a string.")
    if requested:
        meta = reconcile_job_meta(job_dir_for(requested))
        if meta and meta.get("job_id") == requested and status in ("all", meta.get("status")):
            if not any(job["job_id"] == requested for job in jobs):
                sid = monitor_runtime_session_id(meta)
                info = lookup_sessions_runtime_info([sid]).get(sid) if sid else None
                jobs = [*jobs[: limit - 1], monitor_job_summary(meta, info)]
                jobs.sort(key=lambda job: job["created_at"], reverse=True)
            return jobs, meta
    job_id = resolve_selected_job_id(requested, jobs)
    return jobs, reconcile_job_meta(job_dir_for(job_id)) if job_id else None


def monitor_metadata(meta: Dict[str, Any], parsed: Dict[str, Any]) -> Dict[str, Any]:
    fields = {"job_id": 255, "mode": 40, "status": 40, "sandbox": 40, "cwd": 4096, "created_at": 48,
              "finished_at": 48, "codex_session_id": 160, "profile": 120, "target_session_id": 160, **ROUTING_FIELDS}
    compact: Dict[str, Any] = {key: monitor_text(meta.get(key), limit) or None for key, limit in fields.items()}
    compact["codex_session_id"] = compact["codex_session_id"] or parsed["session_id"]
    sid = monitor_runtime_session_id(compact)
    if sid:
        info = lookup_sessions_runtime_info([sid]).get(sid)
        if info:
            for key, value in zip(("model", "reasoning_effort"), info):
                if not compact[key] and (text := monitor_text(value, ROUTING_FIELDS[key])):
                    compact[key] = text
                    if compact[f"{key}_source"] is None:
                        compact[f"{key}_source"] = "session_db"
    for key in ("exit_code", "pid", "worktree"):
        value = meta.get(key)
        compact[key] = value if type(value) in (int, bool) and -(2**31) <= value < 2**31 else None
    return compact


def monitor_artifacts(job_dir: Path) -> Dict[str, str]:
    return {"job_dir": str(job_dir.absolute()), **{
        key: str((job_dir / name).absolute()) for key, name in (
            ("prompt", "prompt.md"), ("events", "events.jsonl"), ("stderr", "stderr.log"), ("last_message", "last_message.md"),
        )
    }}


def monitor_stderr(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 96000))
            tail = stream.read(96000).decode("utf-8", errors="replace")
    except OSError:
        return ""
    return "".join(tail.splitlines(keepends=True)[-80:])[-24000:]


def monitor_integer(args: Dict[str, Any], key: str, default: int, minimum: int, maximum: int) -> int:
    value = args.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ToolError(f"{key} must be an integer between {minimum} and {maximum}.")
    return value


def tool_success_result(result: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
        "structuredContent": result,
        "isError": False,
    }


def fit_monitor_result(result: Dict[str, Any], active_key: str, budget: int) -> Dict[str, Any]:
    """Budget both MCP representations, including escaping and pretty-printed content."""
    active = result[active_key] or {}
    events = active.get("events", active.get("recent_events", []))
    git = active.get("git") or {}
    for divisor in (1, 2, 4, 8, 16, 32, 64, 128):
        size = len(json.dumps(tool_success_result(result), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size <= budget:
            return result

        for record, keys in (
            (active, ("prompt", "last_message", "prompt_preview", "last_message_preview", "stderr_tail")),
            (git, ("diff_patch", "diff_stat", "status_short")),
        ):
            for key in keys:
                value = record.get(key)
                if not value or len(value) <= 512:
                    continue
                length = max(512, len(value) // 2)
                record[key] = value[-length:] if key == "stderr_tail" else value[:length]
                if key in ("prompt", "last_message", "diff_patch", "diff_stat", "status_short"):
                    flag = "diff_truncated" if key == "diff_patch" else f"{key}_truncated"
                    record[flag] = True

        for job in result["jobs"]:
            job["prompt_preview"] = job["prompt_preview"][: 90 // divisor]
            job["cwd_name"] = job["cwd_name"][: 90 // divisor]
            job["prompt_title"] = job["prompt_title"][: max(24, 90 // divisor)]
        for event in events:
            for key in ("output_preview", "text", "command", "error"):
                if key in event:
                    event[key] = event[key][: 300 // divisor]
            if "changes" in event:
                event["changes"] = event["changes"][: max(1, 10 // divisor)]
                # Keep runtime fields and recent events when long paths dominate the opening preview.
                if active_key == "active_summary" and divisor >= 32:
                    for change in event["changes"]:
                        path = change["path"]
                        if len(path) > 96:
                            change["path"] = path[:32] + "…" + path[-63:]
        if divisor >= 4 and len(events) > 15:
            del events[: len(events) // 2]
    if len(json.dumps(tool_success_result(result), ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= budget:
        return result
    raise ToolError("Monitor response exceeds its size budget.")


def build_monitor_active(meta: Dict[str, Any], tail_events: int) -> Tuple[Path, Dict[str, Any], Dict[str, Any]]:
    job_dir = job_dir_for(meta["job_id"])
    parsed = parse_monitor_events(job_dir / "events.jsonl", tail_events)
    active = {
        "meta": monitor_metadata(meta, parsed), "elapsed_seconds": monitor_elapsed(meta),
        "usage": parsed["usage"] or monitor_usage(meta.get("usage")), "event_count": parsed["event_count"],
        "artifacts": monitor_artifacts(job_dir),
    }
    return job_dir, parsed, active


def monitor_message(job_dir: Path, parsed: Dict[str, Any], cap: int) -> Tuple[str, bool, int]:
    message, truncated, total = read_text_capped(job_dir / "last_message.md", cap)
    fallback = parsed["last_agent_message"]
    if not message.strip() and not truncated and fallback:
        return monitor_text(fallback, cap), len(fallback) > cap, len(fallback)
    return message, truncated, total


def tool_codex_open_monitor(args: Dict[str, Any]) -> Dict[str, Any]:
    limit = monitor_integer(args, "limit", 20, 1, 50)
    tab = args.get("tab", "timeline")
    if tab not in MONITOR_TABS:
        raise ToolError("Unknown monitor tab.")
    jobs, meta = monitor_selection(args, limit, "all")
    active = None
    if meta:
        job_dir, parsed, active = build_monitor_active(meta, 15)
        active.update(
            recent_events=parsed["events"],
            prompt_preview=read_text_capped(job_dir / "prompt.md", 2000)[0],
            last_message_preview=monitor_message(job_dir, parsed, 2000)[0],
        )
    return fit_monitor_result({
        "server_time": utc_now_iso(), "initial_tab": tab, "selected_job_id": meta["job_id"] if meta else None,
        "jobs": jobs, "active_summary": active,
    }, "active_summary", 78000)


def tool_codex_monitor_snapshot(args: Dict[str, Any]) -> Dict[str, Any]:
    limit = monitor_integer(args, "limit", 30, 1, 50)
    tail_events = monitor_integer(args, "tail_events", 120, 0, 200)
    status = args.get("status", "all")
    include_git = args.get("include_git_diff", True)
    if status not in MONITOR_STATUSES:
        raise ToolError("Unknown monitor status filter.")
    if not isinstance(include_git, bool):
        raise ToolError("include_git_diff must be a boolean.")
    jobs, meta = monitor_selection(args, limit, status)
    active = None
    if meta:
        job_dir, parsed, active = build_monitor_active(meta, tail_events)
        prompt, prompt_truncated, prompt_total = read_text_capped(job_dir / "prompt.md", 120000)
        message, message_truncated, message_total = monitor_message(job_dir, parsed, 120000)
        active.update(
            prompt=prompt, prompt_truncated=prompt_truncated, prompt_total_chars=prompt_total, events=parsed["events"],
            last_message=message, last_message_truncated=message_truncated, last_message_total_chars=message_total,
            git=collect_git_details(meta.get("cwd") or "") if include_git else None,
            stderr_tail=monitor_stderr(job_dir / "stderr.log"),
        )
    return fit_monitor_result({
        "server_time": utc_now_iso(), "selected_job_id": meta["job_id"] if meta else None, "jobs": jobs,
        "active_job": active,
    }, "active_job", 649000)


TASK_TYPE_SCHEMA = {"type": "string", "enum": list(TASK_TYPES), "default": "auto"}
REASONING_EFFORT_SCHEMA = {
    "type": "string",
    "description": (
        "Optional reasoning effort override (e.g. 'high', 'xhigh', 'max'). "
        "Defaults to 'high' on new/fork/review jobs; omitted on resume unless explicitly set."
    ),
}

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "codex_list_sessions",
        "description": (
            "Read-only query of local Codex sessions from ~/.codex/state_5.sqlite "
            "(fallback session_index.jsonl). Use before codex_resume or codex_fork to find session_id and cwd."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Substring filter on id, title, name, preview, or cwd."},
                "cwd": {"type": "string", "description": "Substring filter on working directory."},
                "pinned_only": {"type": "boolean", "default": False},
                "include_archived": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_submit",
        "description": (
            "Submit a new asynchronous Codex CLI task (codex exec). Returns job_id immediately. "
            "Blocks concurrent writable jobs on the same cwd unless worktree=true or allow_concurrent_cwd=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Detailed task specification for Codex."},
                "cwd": {"type": "string", "description": "Target working directory path."},
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write", "danger-full-access"],
                    "default": "workspace-write",
                },
                "worktree": {"type": "boolean", "default": False},
                "model": {"type": "string"},
                "task_type": TASK_TYPE_SCHEMA,
                "reasoning_effort": REASONING_EFFORT_SCHEMA,
                "profile": {"type": "string"},
                "images": {"type": "array", "items": {"type": "string"}},
                "add_dirs": {"type": "array", "items": {"type": "string"}},
                "skip_git_repo_check": {"type": "boolean", "default": False},
                "ephemeral": {"type": "boolean", "default": False},
                "allow_concurrent_cwd": {"type": "boolean", "default": False},
            },
            "required": ["prompt", "cwd"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_resume",
        "description": (
            "Continue an existing Codex session asynchronously (codex exec resume). "
            "Resolves cwd from state_5.sqlite if omitted. Refuses if another codex-bridge job is running on the same session_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Codex session UUID or thread name."},
                "prompt": {"type": "string", "description": "Follow-up task or review feedback."},
                "cwd": {"type": "string"},
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write", "danger-full-access"],
                    "default": "workspace-write",
                },
                "worktree": {"type": "boolean", "default": False},
                "model": {"type": "string"},
                "task_type": TASK_TYPE_SCHEMA,
                "reasoning_effort": REASONING_EFFORT_SCHEMA,
                "images": {"type": "array", "items": {"type": "string"}},
                "skip_git_repo_check": {"type": "boolean", "default": False},
                "allow_concurrent_cwd": {"type": "boolean", "default": False},
            },
            "required": ["session_id", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_fork",
        "description": (
            "Fork an existing Codex session into a new session asynchronously (codex exec fork) "
            "without mutating the original long-running thread."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Source Codex session UUID or thread name."},
                "prompt": {"type": "string", "description": "Task instructions for the forked session."},
                "cwd": {"type": "string"},
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write", "danger-full-access"],
                    "default": "workspace-write",
                },
                "worktree": {"type": "boolean", "default": False},
                "model": {"type": "string"},
                "task_type": TASK_TYPE_SCHEMA,
                "reasoning_effort": REASONING_EFFORT_SCHEMA,
                "images": {"type": "array", "items": {"type": "string"}},
                "skip_git_repo_check": {"type": "boolean", "default": False},
                "allow_concurrent_cwd": {"type": "boolean", "default": False},
            },
            "required": ["session_id", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_review",
        "description": "Run a non-interactive read-only Codex code review asynchronously (codex exec review).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string"},
                "base": {"type": "string"},
                "commit": {"type": "string"},
                "uncommitted": {"type": "boolean", "default": True},
                "prompt": {"type": "string"},
                "model": {"type": "string"},
                "reasoning_effort": REASONING_EFFORT_SCHEMA,
            },
            "required": ["cwd"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_job_status",
        "description": "Check status, elapsed time, codex_session_id, recent events, and stderr tail of a codex-bridge job.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "tail_events": {"type": "integer", "minimum": 0, "maximum": 50, "default": 10},
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_job_result",
        "description": (
            "Fetch final result, last_message, codex_session_id, usage, artifact paths, and optional git diff summary for a job."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "include_git_diff": {"type": "boolean", "default": True},
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_job_cancel",
        "description": "Terminate a running codex-bridge job's process group and mark it cancelled.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_list_jobs",
        "description": "List recent codex-bridge jobs sorted by creation time descending.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "status": {
                    "type": "string",
                    "enum": ["running", "completed", "failed", "cancelled"],
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_open_monitor",
        "title": "Codex 监控",
        "description": "Open or update the Antigravity Codex 监控 UI panel (side pane or global view).",
        "_meta": {
            "ui": {"resourceUri": MONITOR_APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Codex 监控"},
                    {"type": "global", "title": "Codex 监控"},
                ],
            },
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "tab": {"type": "string", "enum": list(MONITOR_TABS), "default": "timeline"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_monitor_snapshot",
        "description": "Read the Codex monitor task queue and selected job details.",
        "_meta": {"ui": {"visibility": ["app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 30},
                "status": {"type": "string", "enum": list(MONITOR_STATUSES), "default": "all"},
                "tail_events": {"type": "integer", "minimum": 0, "maximum": 200, "default": 120},
                "include_git_diff": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
]

TOOL_HANDLERS = {
    "codex_list_sessions": tool_codex_list_sessions,
    "codex_submit": tool_codex_submit,
    "codex_resume": tool_codex_resume,
    "codex_fork": tool_codex_fork,
    "codex_review": tool_codex_review,
    "codex_job_status": tool_codex_job_status,
    "codex_job_result": tool_codex_job_result,
    "codex_job_cancel": tool_codex_job_cancel,
    "codex_list_jobs": tool_codex_list_jobs,
    "codex_open_monitor": tool_codex_open_monitor,
    "codex_monitor_snapshot": tool_codex_monitor_snapshot,
}


def send_json_line(payload: Dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = line.encode("utf-8")
    with STDOUT_LOCK:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def send_result(req_id: Any, result: Any) -> None:
    send_json_line({"jsonrpc": "2.0", "id": req_id, "result": result})


def send_error(req_id: Any, code: int, message: str) -> None:
    send_json_line(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }
    )


def read_monitor_resource(req_id: Any, uri: Any) -> None:
    if uri != MONITOR_APP_URI:
        send_error(req_id, -32602, f"Unknown resource uri: {uri}")
        return
    override = os.environ.get("CODEX_BRIDGE_APP_HTML")
    path = Path(override).expanduser() if override else DEFAULT_APP_HTML_PATH
    try:
        with path.open("rb") as stream:
            html_bytes = stream.read(MAX_APP_HTML_BYTES + 1)
        if len(html_bytes) > MAX_APP_HTML_BYTES:
            raise ValueError("HTML exceeds the 10 MiB limit")
        html_text = html_bytes.decode("utf-8")
        if not html_text.strip():
            raise ValueError("HTML is empty")
    except (OSError, ValueError) as exc:
        send_error(req_id, -32603, f"Cannot read monitor HTML at {path}: {exc}")
        return
    send_result(req_id, {"contents": [{
        "uri": MONITOR_APP_URI, "mimeType": MONITOR_APP_MIME, "text": html_text,
        "_meta": {"ui": {"prefersBorder": False}},
    }]})


def handle_request(req: Dict[str, Any]) -> None:
    method = req.get("method")
    has_id = "id" in req
    req_id = req.get("id")
    params = req.get("params") or {}

    if not has_id:
        # Notification: do not respond.
        return

    if method == "initialize":
        proto = params.get("protocolVersion") or "2024-11-05"
        send_result(
            req_id,
            {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}},
                "serverInfo": {"name": "codex-bridge", "version": "1.2.0"},
            },
        )
        return

    if method == "ping":
        send_result(req_id, {})
        return

    if method == "tools/list":
        send_result(req_id, {"tools": TOOL_DEFINITIONS})
        return

    if method == "resources/list":
        send_result(req_id, {"resources": [{
            "uri": MONITOR_APP_URI, "name": "Codex 监控",
            "description": "Real-time monitor for codex-bridge jobs, prompts, timeline, results, and git diffs.",
            "mimeType": MONITOR_APP_MIME, "_meta": {"ui": {"prefersBorder": False}},
        }]})
        return

    if method == "resources/read":
        read_monitor_resource(req_id, params.get("uri"))
        return

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            send_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": "Tool arguments must be a JSON object."},
                                ensure_ascii=False,
                            ),
                        }
                    ],
                    "isError": True,
                },
            )
            return

        handler = TOOL_HANDLERS.get(tool_name)
        if handler is None:
            send_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": f"Unknown tool: {tool_name}"},
                                ensure_ascii=False,
                            ),
                        }
                    ],
                    "isError": True,
                },
            )
            return

        try:
            result = handler(arguments)
            send_result(req_id, tool_success_result(result))
        except Exception as exc:
            send_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": str(exc)},
                                ensure_ascii=False,
                                indent=2,
                            ),
                        }
                    ],
                    "isError": True,
                },
            )
        return

    send_error(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    ensure_state_dir()
    if DEFAULT_MODEL_STRATEGY.lower() in AUTO_MODELS:
        maybe_refresh_models_cache_async()
    while True:
        raw = sys.stdin.buffer.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as exc:
            send_error(None, -32700, f"Parse error: {exc}")
            continue
        if not isinstance(req, dict):
            send_error(None, -32600, "Invalid Request: expected JSON object")
            continue
        try:
            handle_request(req)
        except Exception as exc:
            print(f"[codex-bridge] unhandled error: {exc}", file=sys.stderr)
            if "id" in req:
                send_error(req.get("id"), -32603, f"Internal error: {exc}")


if __name__ == "__main__":
    main()
