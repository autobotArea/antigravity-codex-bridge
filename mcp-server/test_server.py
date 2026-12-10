#!/usr/bin/env python3
"""Offline end-to-end test suite for codex-bridge MCP server."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path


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
inv_path = log_dir / f"inv_{time.time_ns()}.json"
inv_path.write_text(json.dumps({"args": args, "prompt": prompt}), encoding="utf-8")

if "SLEEP_LONG" in prompt:
    print(json.dumps({"type": "thread.started", "thread_id": "thread-sleep-001"}), flush=True)
    time.sleep(30)
    sys.exit(0)

sid = "thread-mock-12345"
if "resume" in args:
    pos = args.index("resume")
    for tok in args[pos + 1:]:
        if not tok.startswith("-") and tok != str(out_file):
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
        self.proc.wait(timeout=5)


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
        tmp_path = Path(tmp)
        state_dir = tmp_path / "jobs"
        mock_bin = tmp_path / "mock_codex"
        log_dir = tmp_path / "inv_logs"
        work_dir = tmp_path / "workspace"
        work_dir.mkdir(parents=True, exist_ok=True)

        mock_bin.write_text(MOCK_CODEX_SCRIPT, encoding="utf-8")
        mock_bin.chmod(mock_bin.stat().st_mode | stat.S_IXUSR)

        env = os.environ.copy()
        env["CODEX_BIN"] = str(mock_bin)
        env["CODEX_BRIDGE_STATE_DIR"] = str(state_dir)
        env["MOCK_CODEX_LOG_DIR"] = str(log_dir)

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

            # 3. codex_list_sessions (real read-only state_5.sqlite)
            is_err, sessions = client.call_tool("codex_list_sessions", {"limit": 5})
            assert not is_err, sessions
            assert "sessions" in sessions and isinstance(sessions["sessions"], list)
            assert sessions["count"] == len(sessions["sessions"])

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
                f"OK: all 8 MCP test groups passed (real sessions sample count={sessions['count']}, "
                f"jobs tested={list_res['count']})."
            )
        finally:
            client.close()


if __name__ == "__main__":
    run_tests()
