#!/usr/bin/env python3
"""Offline end-to-end test suite for codex-bridge MCP server."""

from contextlib import closing
import datetime
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import server


SERVER_PATH = Path(__file__).resolve().parent / "server.py"

MOCK_CODEX_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
prompt = ""
if "-" in args:
    prompt = sys.stdin.read()

out_file = None
if "-o" in args:
    idx = args.index("-o")
    if idx + 1 < len(args):
        out_file = Path(args[idx + 1])

# Record invocation for assertions
log_dir = Path(os.environ["MOCK_CODEX_LOG_DIR"])
log_dir.mkdir(parents=True, exist_ok=True)
inv_path = log_dir / f"inv_{time.time_ns()}_{os.getpid()}.json"
temp_path = inv_path.with_suffix(".tmp")
temp_path.write_text(json.dumps({"args": args, "prompt": prompt}), encoding="utf-8")
temp_path.replace(inv_path)

if args[:2] == ["debug", "models"]:
    gate = os.environ.get("MOCK_REFRESH_GATE")
    if gate:
        deadline = time.monotonic() + 5
        while not Path(gate).exists():
            if time.monotonic() > deadline:
                sys.exit(1)
            time.sleep(0.01)
    payload = os.environ.get("MOCK_REFRESH_CACHE_JSON")
    if payload is not None:
        cache = Path(os.environ["CODEX_HOME"]) / "models_cache.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(cache)
        print(payload)
    sys.exit(0)

if "SLEEP_LONG" in prompt:
    print(json.dumps({"type": "thread.started", "thread_id": "thread-sleep-001"}), flush=True)
    time.sleep(30)
    sys.exit(0)

sid = "thread-mock-12345"
if "resume" in args:
    tokens = iter(args[args.index("resume") + 1:])
    for tok in tokens:
        if tok in {"-m", "-o", "-c", "-C", "-s", "-a", "-p", "-i", "--add-dir"}:
            next(tokens, None)
        elif not tok.startswith("-"):
            sid = tok
            break
elif "fork" in args:
    sid = "thread-forked-67890"

print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
msg = f"MOCK_OK mode={' '.join(args[:8])} prompt={prompt.strip()}"
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": msg}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 34}}), flush=True)

if out_file is not None:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(msg + "\\n", encoding="utf-8")
"""


def offline_env(root: Path) -> dict:
    """Keep sessions, jobs, models and all CLI invocations inside a temporary directory."""
    home = root / "codex-home"
    home.mkdir(parents=True, exist_ok=True)
    session = {"id": "offline-thread", "thread_name": "Offline example"}
    (home / "session_index.jsonl").write_text(json.dumps(session) + "\n", encoding="utf-8")
    mock_bin = root / "mock_codex"
    mock_bin.write_text(MOCK_CODEX_SCRIPT, encoding="utf-8")
    mock_bin.chmod(mock_bin.stat().st_mode | stat.S_IXUSR)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CODEX_BRIDGE_", "MOCK_REFRESH_"))}
    env.update(
        CODEX_BIN=str(mock_bin), CODEX_HOME=str(home), CODEX_BRIDGE_STATE_DIR=str(root / "jobs"),
        CODEX_BRIDGE_MODEL_CACHE_TTL_SEC="0", MOCK_CODEX_LOG_DIR=str(root / "inv_logs"),
    )
    return env


class McpClient:
    def __init__(self, env: dict):
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            bufsize=1,
        )
        self._id = 0

    def request(self, method: str, params=None) -> dict:
        self._id += 1
        req_id = self._id
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            stderr_out = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"MCP server closed stdout unexpectedly. stderr={stderr_out}")
        resp = json.loads(line)
        assert resp.get("id") == req_id, f"Mismatched id: {resp}"
        return resp

    def notify(self, method: str, params=None) -> None:
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def call_tool(self, name: str, arguments: dict) -> tuple[bool, dict]:
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        assert "result" in resp, f"Expected result, got {resp}"
        res = resp["result"]
        is_error = bool(res.get("isError"))
        text = res["content"][0]["text"]
        return is_error, json.loads(text)

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        rc = self.proc.wait(timeout=5)
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        assert rc == 0, rc


def wait_for_terminal(client: McpClient, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        is_err, data = client.call_tool("codex_job_status", {"job_id": job_id})
        assert not is_err, data
        if data["status"] != "running":
            return data
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not finish within {timeout}s")


def run_tests() -> None:
    with tempfile.TemporaryDirectory(prefix="codex_bridge_test_") as tmp:
        tmp_path = Path(tmp).resolve()
        env = offline_env(tmp_path)
        log_dir = Path(env["MOCK_CODEX_LOG_DIR"])
        work_dir = tmp_path / "workspace"
        work_dir.mkdir(parents=True, exist_ok=True)

        client = McpClient(env)
        try:
            # 1. initialize, notification, ping
            init_resp = client.request(
                "initialize",
                {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            )
            assert init_resp["result"]["serverInfo"]["name"] == "codex-bridge"
            client.notify("notifications/initialized")
            ping_resp = client.request("ping")
            assert ping_resp["result"] == {}

            # 2. tools/list
            tools_resp = client.request("tools/list")
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            expected_tools = {
                "codex_list_sessions",
                "codex_submit",
                "codex_resume",
                "codex_fork",
                "codex_review",
                "codex_job_status",
                "codex_job_result",
                "codex_job_cancel",
                "codex_list_jobs",
            }
            assert tool_names == expected_tools | {"codex_open_monitor", "codex_monitor_snapshot"}, tool_names

            # 3. codex_list_sessions with an isolated session index
            is_err, sessions = client.call_tool("codex_list_sessions", {"limit": 5})
            assert not is_err, sessions
            assert "sessions" in sessions and isinstance(sessions["sessions"], list)
            assert sessions["count"] == len(sessions["sessions"])
            assert [s["id"] for s in sessions["sessions"]] == ["offline-thread"]

            # 4. codex_submit + status + result
            is_err, sub = client.call_tool(
                "codex_submit",
                {"prompt": "Implement feature X", "cwd": str(work_dir), "model": "gpt-5-codex"},
            )
            assert not is_err, sub
            job1 = sub["job_id"]
            st1 = wait_for_terminal(client, job1)
            assert st1["status"] == "completed", st1
            is_err, res1 = client.call_tool("codex_job_result", {"job_id": job1})
            assert not is_err, res1
            assert res1["codex_session_id"] == "thread-mock-12345", res1
            assert "Implement feature X" in res1["last_message"], res1
            assert res1["usage"] == {"input_tokens": 12, "output_tokens": 34}, res1

            # 5. codex_resume & codex_fork argv verification
            is_err, res_sub = client.call_tool(
                "codex_resume",
                {"session_id": "thread-long-999", "prompt": "Apply review fix", "cwd": str(work_dir)},
            )
            assert not is_err, res_sub
            st_res = wait_for_terminal(client, res_sub["job_id"])
            assert st_res["status"] == "completed", st_res
            is_err, res_data = client.call_tool("codex_job_result", {"job_id": res_sub["job_id"]})
            assert not is_err and res_data["codex_session_id"] == "thread-long-999", res_data

            is_err, fork_sub = client.call_tool(
                "codex_fork",
                {"session_id": "thread-long-999", "prompt": "Forked branch task", "cwd": str(work_dir)},
            )
            assert not is_err, fork_sub
            st_fork = wait_for_terminal(client, fork_sub["job_id"])
            assert st_fork["status"] == "completed", st_fork
            is_err, fork_data = client.call_tool("codex_job_result", {"job_id": fork_sub["job_id"]})
            assert not is_err and fork_data["codex_session_id"] == "thread-forked-67890", fork_data

            # Check recorded mock CLI args for resume and fork
            invs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(log_dir.glob("inv_*.json"))]
            resume_invs = [i for i in invs if "resume" in i["args"]]
            fork_invs = [i for i in invs if "fork" in i["args"]]
            assert resume_invs and resume_invs[-1]["args"][-2:] == ["thread-long-999", "-"], resume_invs
            assert resume_invs[-1]["prompt"] == "Apply review fix"
            assert fork_invs and fork_invs[-1]["args"][-2:] == ["thread-long-999", "-"], fork_invs
            assert fork_invs[-1]["prompt"] == "Forked branch task"

            is_err, review = client.call_tool("codex_review", {"cwd": str(work_dir), "prompt": "Review the changes"})
            assert not is_err, review
            review_status = wait_for_terminal(client, review["job_id"])
            assert review_status["status"] == "completed" and review_status["sandbox"] == "read-only", review_status
            is_err, review_result = client.call_tool("codex_job_result", {"job_id": review["job_id"]})
            assert not is_err and "MOCK_OK" in review_result["last_message"], review_result

            # 6. Concurrent cwd guard + read-only / worktree bypass + cancel
            is_err, long_sub = client.call_tool(
                "codex_submit",
                {"prompt": "SLEEP_LONG task", "cwd": str(work_dir)},
            )
            assert not is_err, long_sub
            long_job = long_sub["job_id"]
            time.sleep(0.2)

            # Should reject overlapping writable job on same cwd
            is_err, conflict = client.call_tool(
                "codex_submit",
                {"prompt": "Conflicting write", "cwd": str(work_dir)},
            )
            assert is_err and "already running" in conflict["error"], conflict

            # Should allow read-only job on same cwd
            is_err, ro_sub = client.call_tool(
                "codex_submit",
                {"prompt": "Readonly check", "cwd": str(work_dir), "sandbox": "read-only"},
            )
            assert not is_err, ro_sub
            wait_for_terminal(client, ro_sub["job_id"])

            # Should allow worktree=true on same cwd
            is_err, wt_sub = client.call_tool(
                "codex_submit",
                {"prompt": "Worktree task", "cwd": str(work_dir), "worktree": True},
            )
            assert not is_err, wt_sub
            wait_for_terminal(client, wt_sub["job_id"])

            # 7. Cancel long running job
            is_err, cancel_res = client.call_tool("codex_job_cancel", {"job_id": long_job})
            assert not is_err, cancel_res
            assert cancel_res["status"] == "cancelled", cancel_res

            # 8. List jobs descending
            is_err, list_res = client.call_tool("codex_list_jobs", {"limit": 10})
            assert not is_err, list_res
            assert list_res["count"] >= 6, list_res
            statuses = {j["job_id"]: j["status"] for j in list_res["jobs"]}
            assert statuses[long_job] == "cancelled", statuses

            print(
                f"OK: all 8 MCP test groups passed (offline sessions={sessions['count']}, "
                f"jobs tested={list_res['count']})."
            )
        finally:
            client.close()


ASTRA = "gpt-6.3-astra"
SOL = "gpt-6.3-sol"
FROM_ASTRA = "models_cache_latest_gen_astra"
FROM_SOL = "models_cache_latest_gen_sol"
SAME_GEN = "models_cache_latest_gen_fallback"
OLD_DATE = "2001-01-01T00:00:00Z"


def model(slug, priority=1, **changes):
    return {
        "slug": slug, "priority": priority, "visibility": "list", "supported_in_api": True,
        "upgrade": None, "default_reasoning_level": "medium",
        "supported_reasoning_levels": [{"effort": value} for value in ("medium", "high", "xhigh")],
        **changes,
    }


def cache_json(models, fetched_at=OLD_DATE):
    return json.dumps({"fetched_at": fetched_at, "models": models})


def invocations(root):
    return [json.loads(p.read_text(encoding="utf-8"))["args"] for p in (root / "inv_logs").glob("inv_*.json")]


def check_route(client, root, expected_model, source, expected_type="coding", effort="high",
                effort_source="default_high", tool="codex_submit", **options):
    args = {"cwd": str(root), "prompt": "Implement a parser", **options}
    if tool in ("codex_resume", "codex_fork"):
        args["session_id"] = "source-session"
    failed, launch = client.call_tool(tool, args)
    assert not failed, launch
    ref = {"job_id": launch["job_id"]}
    status = wait_for_terminal(client, launch["job_id"])
    assert status["status"] == "completed", status
    if tool == "codex_resume":
        assert status["codex_session_id"] == args["session_id"], status
    meta = json.loads((Path(launch["job_dir"]) / "meta.json").read_text(encoding="utf-8"))
    expected = {
        "model": expected_model, "model_source": source, "task_type": expected_type,
        "reasoning_effort": effort, "reasoning_effort_source": effort_source,
        "models_cache_fetched_at": launch["models_cache_fetched_at"],
    }
    records = [launch, status, meta]
    for name, key in (("codex_job_result", None), ("codex_open_monitor", "active_summary"),
                      ("codex_monitor_snapshot", "active_job")):
        failed, result = client.call_tool(name, ref)
        assert not failed, result
        records.append(result[key]["meta"] if key else result)
    for record in records:
        actual = {k: record[k] for k in expected}
        assert actual == expected, (args, actual, expected)

    cmd = meta["command"][1:]
    assert cmd in invocations(root), cmd
    assert cmd.count("-m") == int(expected_model is not None), cmd
    if expected_model:
        assert cmd[cmd.index("-m") + 1] == expected_model, cmd
    assert cmd.count("-c") == int(effort is not None), cmd
    if effort:
        assert cmd[:2] == ["-c", f"model_reasoning_effort={json.dumps(effort)}"] and cmd.index("exec") >= 2, cmd
    return launch["models_cache_fetched_at"]


def test_routing(root):
    env = offline_env(root)
    cache = Path(env["CODEX_HOME"]) / "models_cache.json"
    excluded = [
        model("gpt-reserve", 0, visibility="hide"), model("gpt-9-sol", 0, visibility="hide"),
        model("gpt-5.6-sol", 0, upgrade={"id": SOL}), model("gpt-8-sol", 0, upgrade={}),
        model("gpt-7-sol", 0, supported_in_api=1), model("  ", 0), None, "bad entry",
    ]
    old = [model(ASTRA, 8), model("gpt-6.2-sol"), model("gpt-6.2-astra"), *excluded]
    both = old + [model(SOL, 9)]
    with closing(McpClient(env)) as client:
        for broken in (None, "{", "[]", '{"models":{}}'):
            if broken is not None:
                cache.write_text(broken, encoding="utf-8")
            assert check_route(client, root, None, "codex_config_fallback") is None
        cache.write_text(cache_json(excluded), encoding="utf-8")
        check_route(client, root, None, "codex_config_fallback")
        cache.write_text(cache_json(old), encoding="utf-8")
        assert check_route(client, root, ASTRA, SAME_GEN, task_type="coding") == OLD_DATE
        for task in ("design", "verification"):
            check_route(client, root, ASTRA, FROM_ASTRA, task, task_type=task)

        cache.write_text(cache_json(both), encoding="utf-8")
        check_route(client, root, SOL, FROM_SOL)
        check_route(client, root, SOL, FROM_SOL, tool="codex_fork", task_type="coding", prompt="review")
        for task in ("design", "verification", "review"):
            check_route(client, root, ASTRA, FROM_ASTRA, task, task_type=task)
        check_route(client, root, ASTRA, FROM_ASTRA, "review", tool="codex_review", prompt=None)
        check_route(client, root, ASTRA, FROM_ASTRA, "verification", sandbox="read-only")
        for prompt in ("架构设计", "分析跨模块根因", "ROOT  CAUSE", "Architecture audit", "验收验证"):
            check_route(client, root, ASTRA, FROM_ASTRA, "design", prompt=prompt, task_type="auto")
        failed, result = client.call_tool("codex_submit", {"cwd": str(root), "prompt": "Fix", "task_type": "bad"})
        assert failed and "task_type" in result["error"], result
        print("OK routing: invalid caches, public models, same-generation preferences, auto prompts and all task types")

        cache.write_text(cache_json(both + [model("gpt-6.4-astra", 100)]), encoding="utf-8")
        check_route(client, root, "gpt-6.4-astra", SAME_GEN)
        check_route(client, root, SOL, "explicit", effort="xhigh", effort_source="explicit",
                    model=f" {SOL} ", reasoning_effort=" xhigh ")
        check_route(client, root, ASTRA, "explicit", "review", "medium", "model_default_fallback",
                    tool="codex_review", model=ASTRA, reasoning_effort="max")
        check_route(client, root, "local", "explicit", effort="max", effort_source="explicit",
                    model="local", reasoning_effort="max")
        check_route(client, root, SOL, "explicit", effort=None, effort_source="codex_config",
                    model=SOL, reasoning_effort="config")

        cache.write_text(cache_json(both), encoding="utf-8")
        check_route(client, root, None, "session_inherited", effort=None, effort_source="session_inherited",
                    tool="codex_resume")
        check_route(client, root, SOL, FROM_SOL, effort="xhigh", effort_source="explicit",
                    tool="codex_resume", model="latest", reasoning_effort="xhigh", images=[str(cache)])
        check_route(client, root, ASTRA, FROM_ASTRA, "design", None, "session_inherited",
                    tool="codex_resume", task_type="design", model="AUTO")
        check_route(client, root, None, "session_inherited", effort="max", effort_source="explicit",
                    tool="codex_resume", reasoning_effort="max")
        assert ["debug", "models"] not in invocations(root)
        print("OK CLI and metadata: 6.4 upgrade, overrides, effort validation, independent resume flags, TTL=0")

    cache.write_text(cache_json([model(SOL, supported_reasoning_levels=[], default_reasoning_level=None),
                                 model(ASTRA, supported_reasoning_levels=None)]), encoding="utf-8")
    with closing(McpClient(dict(env, CODEX_BRIDGE_MODEL_STRATEGY=SOL))) as client:
        check_route(client, root, SOL, "env_override", effort=None, effort_source="codex_config_fallback")
        check_route(client, root, ASTRA, FROM_ASTRA, "design", model="latest", task_type="design")
    with closing(McpClient(dict(env, CODEX_BRIDGE_MODEL_STRATEGY="CONFIG",
                                CODEX_BRIDGE_DEFAULT_REASONING_EFFORT="xhigh"))) as client:
        check_route(client, root, None, "codex_config", effort="xhigh", effort_source="env_default")
        check_route(client, root, None, "session_inherited", effort=None, effort_source="session_inherited",
                    tool="codex_resume")
    with closing(McpClient(dict(env, CODEX_BRIDGE_DEFAULT_REASONING_EFFORT=""))) as client:
        cache.write_text(cache_json([*excluded, model("custom", None), model("priority", "2")]), encoding="utf-8")
        check_route(client, root, "priority", "models_cache_priority_fallback", effort=None, effort_source="codex_config")
        cache.write_text(cache_json([model("gpt-6.9-sol"), model("gpt-6.10-terra", 3),
                                     model("gpt-6.10-luna", 2)]), encoding="utf-8")
        check_route(client, root, "gpt-6.10-luna", SAME_GEN, effort=None, effort_source="codex_config")
        cache.write_text(cache_json([
            model("GPT-7-SOL", 0, visibility="hide"), model("gpt-7.0-sol", 10),
            model("GPT-7-SOL", 9, supported_reasoning_levels=[{"effort": "max"}]),
        ]), encoding="utf-8")
        check_route(client, root, "GPT-7-SOL", FROM_SOL, effort="max", effort_source="explicit",
                    reasoning_effort="max", sandbox="read-only", task_type="coding")
    print("OK strategies: config, fixed model, env effort, disabled effort, priority and numeric version ordering")


def wait_until(predicate, description):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {description}")


def test_refresh(root):
    env = offline_env(root)
    del env["CODEX_BRIDGE_MODEL_CACHE_TTL_SEC"]  # Exercise the default six-hour TTL.
    cache = Path(env["CODEX_HOME"]) / "models_cache.json"
    fresh = datetime.datetime.now(datetime.timezone.utc).isoformat()
    new_cache = cache_json([model("gpt-6.4-astra")], fresh)
    gate = root / "release-refresh"
    env.update(MOCK_REFRESH_GATE=str(gate), MOCK_REFRESH_CACHE_JSON=new_cache)
    cache.write_text(cache_json([model(ASTRA)], fresh), encoding="utf-8")
    with closing(McpClient(env)) as client:
        client.request("initialize")
        assert not invocations(root)
        stale_cache = cache_json([model(ASTRA)], OLD_DATE)
        cache.write_text(stale_cache, encoding="utf-8")
        # The mock cannot update the cache until two jobs have finished. Waiting for
        # debug models on the MCP thread would time out the mock and fail this test.
        try:
            assert check_route(client, root, ASTRA, SAME_GEN) == OLD_DATE
            wait_until(lambda: ["debug", "models"] in invocations(root), "debug models invocation")
            check_route(client, root, ASTRA, SAME_GEN)
            assert cache.read_text(encoding="utf-8") == stale_cache
        finally:
            gate.touch()
        wait_until(lambda: cache.read_text(encoding="utf-8") == new_cache, "atomic cache refresh")
        assert check_route(client, root, "gpt-6.4-astra", SAME_GEN) == fresh
        assert invocations(root).count(["debug", "models"]) == 1
    print("OK nonblocking refresh: two jobs finished before release, one refresh, next job used 6.4")

    # Missing-cache startup preheat must work without any dispatch.
    warm = root / "preheat"
    env = offline_env(warm)
    env.update(CODEX_BRIDGE_MODEL_CACHE_TTL_SEC="10", CODEX_BRIDGE_MODEL_STRATEGY="auto",
               MOCK_REFRESH_CACHE_JSON=new_cache)
    cache = Path(env["CODEX_HOME"]) / "models_cache.json"
    with closing(McpClient(env)) as client:
        client.request("initialize")
        wait_until(cache.is_file, "startup preheat")
        assert invocations(warm) == [["debug", "models"]]
        assert cache.read_text(encoding="utf-8") == new_cache
    print("OK startup preheat: a missing cache was populated without a job")


def test_refresh_limits(root):
    for value, expected in (("0", 0), ("17", 17), ("-1", 21600), ("bad", 21600), ("", 21600)):
        with patch.dict(os.environ, CODEX_BRIDGE_MODEL_CACHE_TTL_SEC=value):
            assert server.model_cache_ttl_sec() == expected

    cache = root / "models_cache.json"
    with patch.object(server, "CODEX_HOME", root), patch.object(server, "MODEL_CACHE_TTL_SEC", 10), \
            patch.object(server, "_last_refresh_attempt_ts", None), patch.object(server, "_refresh_in_flight", False), \
            patch.object(server.time, "monotonic", return_value=1000) as clock, \
            patch.object(server.threading, "Thread") as thread:
        for invalid in (None, "invalid"):
            cache.write_text(cache_json([model(ASTRA)], invalid), encoding="utf-8")
            assert server.maybe_refresh_models_cache_async().timestamp == cache.stat().st_mtime
        fresh = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for stamp in (fresh, fresh.replace("+00:00", "Z")):
            cache.write_text(cache_json([model(ASTRA)], stamp), encoding="utf-8")
            os.utime(cache, (1, 1))
            assert server.maybe_refresh_models_cache_async().fetched_at == stamp
        thread.assert_not_called()

        for suffix in ("Z", "+00:00"):
            cache.write_text(cache_json([], "2001-01-01T00:00:00.123456789" + suffix), encoding="utf-8")
            assert server.read_models_cache().timestamp == 978307200.123456

        cache.write_text('{"models":[]}', encoding="utf-8")
        os.utime(cache, (1, 1))
        server.maybe_refresh_models_cache_async()
        thread.return_value.start.assert_called_once()
        assert thread.call_args.kwargs["daemon"] is True
        clock.return_value = 1300
        server.maybe_refresh_models_cache_async()
        thread.assert_called_once()  # Still in flight even after the cooldown.
        clock.return_value = 1299
        with patch.object(server.subprocess, "run", side_effect=subprocess.TimeoutExpired("codex", 15)) as run:
            thread.call_args.kwargs["target"]()
            run.assert_called_once_with(
                [server.CODEX_BIN, "debug", "models"], env=server.build_subprocess_env(),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
            )
        assert not server._refresh_in_flight
        server.maybe_refresh_models_cache_async()
        thread.assert_called_once()  # Failure still consumes the 300-second cooldown.
        clock.return_value = 1300
        thread.return_value.start.side_effect = RuntimeError("cannot start thread")
        server.maybe_refresh_models_cache_async()
        assert thread.call_count == 2 and not server._refresh_in_flight
    print("OK refresh limits: TTL parsing, UTC/mtime, daemon, timeout, failure recovery and 300s cooldown")


if __name__ == "__main__":
    run_tests()
    with tempfile.TemporaryDirectory(prefix="codex_bridge_models_") as tmp:
        root = Path(tmp).resolve()
        test_routing(root / "routing")
        test_refresh(root / "refresh")
        test_refresh_limits(root)
