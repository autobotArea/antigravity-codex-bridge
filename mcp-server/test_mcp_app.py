#!/usr/bin/env python3
"""Exercise the Codex monitor resource and both monitor tools over stdio JSON-RPC."""

import ast
from contextlib import contextmanager
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import tempfile

from test_server import McpClient, offline_env


ROOT = Path(__file__).resolve().parent
URI = "ui://codex-bridge/monitor.html"
MIME = "text/html;profile=mcp-app"
LEGACY = {
    "codex_list_sessions", "codex_submit", "codex_resume", "codex_fork", "codex_review",
    "codex_job_status", "codex_job_result", "codex_job_cancel", "codex_list_jobs",
}
HTML_LIMIT = 10 * 1024 * 1024


@contextmanager
def client_for(state_dir, **changes):
    env = offline_env(state_dir.parent)
    env["CODEX_BRIDGE_STATE_DIR"] = str(state_dir)
    env.update({key: str(value) for key, value in changes.items()})
    client = McpClient(env)
    try:
        init = client.request("initialize", {
            "protocolVersion": "2025-11-25",
            "capabilities": {"extensions": {
                "io.modelcontextprotocol/ui": {"mimeTypes": [MIME]},
                "com.google.antigravity/ui": {"entrypoints": ["aux_pane", "global", "file"]},
            }},
            "clientInfo": {"name": "codex-monitor-test", "version": "1"},
        })["result"]
        assert init["capabilities"] == {"tools": {"listChanged": False}, "resources": {"listChanged": False}}
        assert init["serverInfo"] == {"name": "codex-bridge", "version": "1.2.0"}
        client.notify("notifications/initialized")
        yield client
    finally:
        client.close()


def request_tool(client, name, arguments, budget=None):
    response = client.request("tools/call", {"name": name, "arguments": arguments})
    result = response["result"]
    assert result["isError"] is False, result.get("content", [])[:1]
    data = result["structuredContent"]
    assert result["content"][0]["type"] == "text"
    assert json.loads(result["content"][0]["text"]) == data
    size = len(json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
    if budget is not None:
        assert size < budget, (name, size, budget)
    return data, size


class InlineHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = 0
        self.styles = 0
        self.inside_style = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script":
            self.scripts += 1
            assert "src" not in attrs, attrs
        if tag == "style":
            self.styles += 1
            self.inside_style = True
        for attribute in ("src", "href", "srcset"):
            if attrs.get(attribute):
                assert not re.search(r"(?:https?:)?//", attrs[attribute], re.I), (tag, attrs)
        assert "style" not in attrs, (tag, attrs)

    def handle_endtag(self, tag):
        if tag == "style":
            self.inside_style = False

    def handle_data(self, data):
        if self.inside_style:
            assert not re.search(r"@import\b|@font-face\b|url\([^)]*(?:https?:)?//", data, re.I)


def test_protocol(client):
    resource, = client.request("resources/list")["result"]["resources"]
    assert resource["uri"] == URI and resource["name"] == "Codex 监控" and resource["mimeType"] == MIME
    assert resource["_meta"]["ui"] == {"prefersBorder": False}
    content, = client.request("resources/read", {"uri": URI})["result"]["contents"]
    assert content["uri"] == URI and content["mimeType"] == MIME and content["_meta"]["ui"] == {"prefersBorder": False}
    html = content["text"].encode("utf-8")
    assert 5000 < len(html) < HTML_LIMIT and html == (ROOT / "monitor.html").read_bytes()
    assert b"applyHostStyleVariables" in html and b"applyDocumentTheme" in html
    assert b'id="job-runtime"' in html and 'name:"Codex 监控",version:"1.2.0"' in content["text"]
    parser = InlineHTML()
    parser.feed(content["text"])
    assert (parser.scripts, parser.styles) == (1, 1)
    missing = client.request("resources/read", {"uri": "ui://codex-bridge/missing.html"})["error"]
    assert missing["code"] == -32602 and "Unknown resource uri" in missing["message"]
    print(f"OK initialize 1.2.0 and MCP resource: {len(html)} bytes, 1 inline script, 1 inline stylesheet, 0 external references")

    tools = {tool["name"]: tool for tool in client.request("tools/list")["result"]["tools"]}
    assert set(tools) == LEGACY | {"codex_open_monitor", "codex_monitor_snapshot"}
    additions = {
        "codex_submit": {"task_type", "reasoning_effort"},
        "codex_resume": {"task_type", "reasoning_effort"},
        "codex_fork": {"task_type", "reasoning_effort"},
        "codex_review": {"reasoning_effort"},
    }
    for name, tool in tools.items():
        schema = tool["inputSchema"]
        assert schema["additionalProperties"] is False
        properties = schema["properties"]
        added = additions.get(name, set())
        assert set(properties) & {"task_type", "reasoning_effort"} == added
        assert added.isdisjoint(schema.get("required", []))
        if "task_type" in added:
            assert properties["task_type"] == {
                "type": "string", "enum": ["auto", "coding", "design", "verification", "review"], "default": "auto",
            }
        if "reasoning_effort" in added:
            assert properties["reasoning_effort"]["type"] == "string"
            assert "high" in properties["reasoning_effort"]["description"]
    opening = tools["codex_open_monitor"]
    entries = opening["_meta"]["com.google.antigravity/ui"]["entrypoints"]
    assert {(entry["type"], entry["title"]) for entry in entries} == {("aux_pane", "Codex 监控"), ("global", "Codex 监控")}
    assert opening["_meta"]["ui"]["resourceUri"] == URI
    assert not opening["inputSchema"].get("required")
    snapshot = tools["codex_monitor_snapshot"]
    assert snapshot["_meta"]["ui"]["visibility"] == ["app"]
    assert not snapshot["inputSchema"].get("required")
    assert "visibility" not in tools["codex_job_cancel"].get("_meta", {}).get("ui", {})

    backup = ROOT / "server.py.bak-20261203"
    if backup.is_file():
        tree = ast.parse(backup.read_text(encoding="utf-8"))
        baseline, = [node.value for node in tree.body if isinstance(node, ast.AnnAssign) and node.target.id == "TOOL_DEFINITIONS"]
        originals = {item["name"]: item for item in ast.literal_eval(baseline)}
        assert set(originals) == LEGACY
        for name, original in originals.items():
            previous = original["inputSchema"]
            current = tools[name]["inputSchema"]
            assert current.get("required", []) == previous.get("required", []), name
            assert set(current["properties"]) == set(previous["properties"]) | additions.get(name, set()), name
            for key, definition in previous["properties"].items():
                assert current["properties"][key] == definition, (name, key)
        print("OK tools/list: 9 compatible backup schemas, only optional routing fields added")
    else:
        print("OK tools/list: 9 original names, aux_pane + global, app-only snapshot")


def make_history_fixture(root):
    # A completed pre-1.2 job with no routing fields. Never reconcile the installed jobs directory.
    job = make_job(root / "history", "offline-job", root, "completed", 1)
    (job / "prompt.md").write_text("Inspect the example\n", encoding="utf-8")
    (job / "last_message.md").write_text("Inspection complete\n", encoding="utf-8")
    write_events(job, [
        {"type": "thread.started", "thread_id": "offline-thread"},
        {"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 5}},
    ])
    meta_path = job / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["artifacts"] = {"prompt": str(job / "prompt.md"), "last_message": str(job / "last_message.md")}
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return job.parent


def test_history(client):
    opened, open_size = request_tool(client, "codex_open_monitor", {}, 80000)
    snap, snapshot_size = request_tool(client, "codex_monitor_snapshot", {}, 650000)
    assert opened["initial_tab"] == "timeline" and opened["jobs"] and snap["jobs"]
    assert opened["active_summary"]["meta"]["job_id"] == opened["selected_job_id"]
    assert snap["active_job"]["meta"]["job_id"] == snap["selected_job_id"]
    assert snap["active_job"]["meta"]["model_source"] is None
    for data in (opened, snap):
        assert {"model", "reasoning_effort", "task_type"}.isdisjoint(data["jobs"][0])
    assert len(opened["active_summary"]["recent_events"]) <= 15
    print(f"OK empty arguments and both content formats: open={open_size} bytes, snapshot={snapshot_size} bytes")

    listed, _ = request_tool(client, "codex_list_jobs", {"limit": 100, "status": "completed"})
    sessions, _ = request_tool(client, "codex_list_sessions", {"limit": 5})
    assert sessions["count"] == len(sessions["sessions"])
    assert listed["count"] > 0
    verified = 0
    observed = None
    for job in listed["jobs"]:
        job_id = job["job_id"]
        status, _ = request_tool(client, "codex_job_status", {"job_id": job_id})
        result, _ = request_tool(client, "codex_job_result", {"job_id": job_id})
        assert status["job_id"] == result["job_id"] == job_id
        assert status["status"] == result["status"] == "completed"
        assert "last_message" in result and "artifacts" in result and "recent_events" in status
        verified += 1
        if observed is None:
            paths = result["artifacts"]
            prompt_path = Path(paths["prompt"])
            message_path = Path(paths["last_message"])
            if not prompt_path.is_file() or not message_path.is_file() or status["event_count"] < 1:
                continue
            payload, _ = request_tool(client, "codex_monitor_snapshot", {"job_id": job_id, "limit": 1}, 650000)
            active = payload["active_job"]
            if not (active["prompt"] and active["events"] and active["last_message"]):
                continue
            assert active["event_count"] == status["event_count"]
            assert active["prompt"].strip() == prompt_path.read_text(encoding="utf-8").strip()
            assert active["last_message"].strip() == result["last_message"]
            assert all(Path(path).is_absolute() for path in active["artifacts"].values())
            assert payload["jobs"][0]["job_id"] == payload["selected_job_id"] == job_id
            observed = (job_id, active["event_count"], active["prompt_total_chars"], active["last_message_total_chars"])
    assert observed is not None, "Need a completed historical job with prompt, events and result"
    job_id, events, prompt, message = observed
    print(f"OK historical regression: completed_jobs={verified}, sessions_sample={sessions['count']}")
    print(f"OK offline artifacts: {job_id}, events={events}, prompt_chars={prompt}, last_message_chars={message}")


def test_resource_override(tmp):
    override = tmp / "overridden.html"
    with client_for(tmp / "empty-state", CODEX_BRIDGE_APP_HTML=override) as client:
        for body, expected in ((None, "No such file"), (b" \n", "empty"), (b"a" * (HTML_LIMIT + 1), "10 MiB")):
            if body is not None:
                override.write_bytes(body)
            failure = client.request("resources/read", {"uri": URI})["error"]
            assert failure["code"] == -32603 and expected in failure["message"], failure
        for number in (1, 2):
            body = f"<html><p>version {number}</p></html>"
            override.write_text(body, encoding="utf-8")
            assert client.request("resources/read", {"uri": URI})["result"]["contents"][0]["text"] == body
        empty, _ = request_tool(client, "codex_monitor_snapshot", {}, 650000)
        assert empty["jobs"] == [] and empty["active_job"] is None and empty["selected_job_id"] is None
    print("OK resource override: missing, blank, oversized, hot re-read; empty queue")


def make_job(root, job_id, repo, status, timestamp, **fields):
    job = root / job_id
    job.mkdir(parents=True)
    meta = {"job_id": job_id, "cwd": str(repo), "status": status, "mode": "submit", "sandbox": "workspace-write",
            "created_ts": timestamp, "created_at": f"2026-12-03T00:00:{timestamp:02d}+00:00", "pid": os.getpid()}
    meta.update(fields)
    (job / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return job


def write_events(job, events):
    (job / "events.jsonl").write_text("\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n", encoding="utf-8")


def test_monitor_runtime(tmp):
    jobs = tmp / "runtime-jobs"
    home = tmp / "runtime-home"
    home.mkdir()
    db = sqlite3.connect(home / "state_5.sqlite")
    try:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, model TEXT, reasoning_effort TEXT)")
        db.executemany("INSERT INTO threads VALUES (?, ?, ?)", [
            ("old", "gpt-6.3-astra", "high"), ("target", "gpt-6.3-sol", "medium"),
        ])
        db.commit()
    finally:
        db.close()

    explicit = {"model": "gpt-6.3-sol", "reasoning_effort": "xhigh", "task_type": "coding"}
    make_job(jobs, "new", tmp, "completed", 3, codex_session_id="old", model_source="explicit",
             reasoning_effort_source="explicit", **explicit)
    history = make_job(jobs, "history", tmp, "completed", 2, codex_session_id="old", model=None, reasoning_effort="")
    make_job(jobs, "resume", tmp, "completed", 1, mode="resume", target_session_id="target",
             model="custom", model_source="explicit", reasoning_effort=None, reasoning_effort_source="session_inherited")
    original = (history / "meta.json").read_bytes()
    with client_for(jobs, CODEX_HOME=home) as client:
        for name, key, budget in (("codex_open_monitor", "active_summary", 80000),
                                  ("codex_monitor_snapshot", "active_job", 650000)):
            data, _ = request_tool(client, name, {}, budget)
            current, old, resume = data["jobs"]
            for item in (current, data[key]["meta"]):
                assert explicit.items() <= item.items()
            assert (old["model"], old["reasoning_effort"]) == ("gpt-6.3-astra", "high")
            assert "task_type" not in old
            assert (resume["model"], resume["reasoning_effort"]) == ("custom", "medium")

            # Request each older job outside the one-row page.
            for job in (old, resume):
                selected, _ = request_tool(client, name, {"limit": 1, "job_id": job["job_id"]}, budget)
                row, = selected["jobs"]
                meta = selected[key]["meta"]
                for field in ("job_id", "model", "reasoning_effort"):
                    assert row[field] == meta[field] == job[field]
                if job["job_id"] == "history":
                    assert meta["model_source"] == meta["reasoning_effort_source"] == "session_db"
                else:
                    assert meta["model_source"] == "explicit" and meta["reasoning_effort_source"] == "session_inherited"
    assert (history / "meta.json").read_bytes() == original
    print("OK monitor runtime: explicit fields, historical session DB, resume overrides and off-page selection")


def test_limits_and_selection(tmp):
    jobs = tmp / "jobs"
    repo = tmp / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    tracked = repo / "tracked.txt"
    tracked.write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True)
    # git diff compares the working file with the staged baseline, even without a commit.
    tracked.write_text("测试变更" * 29000 + "\n", encoding="utf-8")
    huge = '测"\\\t\n' * 50000
    running = make_job(jobs, "running-old", repo, "running", 1)
    (running / "prompt.md").write_text("\n# 压力样本\n" + huge, encoding="utf-8")
    (running / "last_message.md").write_text(huge, encoding="utf-8")
    (running / "stderr.log").write_text("old\n" * 50 + ("尾" * 1000 + "\n") * 87 + "last\n", encoding="utf-8")
    changes = [{"path": f"src/{index}-" + "文件" * 110, "kind": "update"} for index in range(40)]
    event = {"type": "item.completed", "item": {"type": "command_execution", "status": "completed", "exit_code": 0,
             "command": "echo " + huge[:600], "aggregated_output": huge[:800], "changes": changes}}
    write_events(running, [event] * 226)
    for stamp in range(2, 51):
        other = make_job(jobs, f"completed-{stamp}", repo, "completed", stamp)
        (other / "prompt.md").write_text("# 标题 " + "中" * 110 + "\n" + huge[:300], encoding="utf-8")
    sample = jobs / "completed-2"
    write_events(sample, [
        {"type": "thread.started", "thread_id": "historical-thread"},
        {"type": "item.completed", "item": {"type": "file_change", "status": "completed", "file_changes": ["src/main.ts"]}},
        {"type": "item.completed", "item": {"type": "command_execution", "output": "hello", "exit_code": 0}},
        {"type": "error", "message": "example error"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "historical fallback"}},
        {"type": "turn.completed", "usage": {"input_tokens": 37, "cached_input_tokens": 15, "output_tokens": 5}},
    ])
    (sample / "last_message.md").write_text("\n", encoding="utf-8")
    with client_for(jobs) as client:
        open_view, open_size = request_tool(client, "codex_open_monitor", {"limit": 50, "tab": "logs"}, 80000)
        assert open_view["initial_tab"] == "logs" and open_view["selected_job_id"] == "running-old"
        assert len(open_view["jobs"]) == 50 and len(open_view["active_summary"]["recent_events"]) == 15
        snap, snapshot_size = request_tool(client, "codex_monitor_snapshot", {"limit": 50, "tail_events": 200}, 650000)
        active = snap["active_job"]
        assert len(snap["jobs"]) == 50 and active["event_count"] == 226
        assert active["events"][-1]["index"] == 226 and len(active["events"]) <= 200
        assert active["prompt"].startswith("\n# 压力样本") and active["prompt_truncated"] and active["prompt_total_chars"] > 120000
        assert active["last_message"].startswith(huge[:8]) and active["last_message_truncated"] and active["last_message_total_chars"] == len(huge)
        assert active["git"]["is_git_repo"] and active["git"]["diff_truncated"] and active["git"]["diff_total_chars"] > 100000
        assert active["git"]["diff_patch"].startswith("diff --git") and active["git"]["status_short"] == "AM tracked.txt"
        assert active["stderr_tail"].endswith("last\n") and "old" not in active["stderr_tail"] and len(active["stderr_tail"]) <= 24000
        explicit, _ = request_tool(client, "codex_monitor_snapshot", {"job_id": "completed-2", "status": "completed", "limit": 1, "include_git_diff": False})
        detail = explicit["active_job"]
        assert explicit["selected_job_id"] == explicit["jobs"][0]["job_id"] == "completed-2"
        assert detail["last_message"] == "historical fallback" and detail["meta"]["codex_session_id"] == "historical-thread"
        assert detail["events"][1]["changes"][0]["path"] == "src/main.ts"
        assert detail["events"][2]["output_preview"] == "hello" and detail["events"][2]["exit_code"] == 0
        assert detail["events"][3]["error"] == "example error" and detail["usage"]["cached_input_tokens"] == 15
        filtered, _ = request_tool(client, "codex_monitor_snapshot", {"job_id": "nonexistent", "status": "completed", "limit": 1, "tail_events": 0, "include_git_diff": False})
        assert filtered["selected_job_id"] == "completed-50" and filtered["active_job"]["events"] == []
        latest, _ = request_tool(client, "codex_monitor_snapshot", {"limit": 1, "tail_events": 0, "include_git_diff": False})
        assert latest["selected_job_id"] == "running-old" and latest["active_job"]["event_count"] == 226
        invalid = client.request("tools/call", {"name": "codex_monitor_snapshot", "arguments": {"job_id": "../escape"}})["result"]
        assert invalid["isError"] is True and "Invalid job_id" in invalid["content"][0]["text"]
        runtime = {"model": "gpt-6.3-astra", "reasoning_effort": "high", "task_type": "verification"}
        for path in jobs.glob("*/meta.json"):
            meta = json.loads(path.read_text(encoding="utf-8"))
            path.write_text(json.dumps({**meta, **runtime}), encoding="utf-8")
        routed, routed_size = request_tool(client, "codex_open_monitor", {"limit": 50}, 80000)
        full, full_size = request_tool(client, "codex_monitor_snapshot", {"limit": 50, "tail_events": 200}, 650000)
        for data in (routed, full):
            assert len(data["jobs"]) == 50 and all(runtime.items() <= job.items() for job in data["jobs"])
        assert len(routed["active_summary"]["recent_events"]) == 15
    print(f"OK oversized fixtures: 50 jobs, 226 events; open={open_size} bytes, snapshot={snapshot_size} bytes")
    print(f"OK 50 jobs with runtime fields: open={routed_size} bytes, snapshot={full_size} bytes")
    print("OK latest running, explicit older selection, invalid ID, status filter, zero event tail, Git and message fallback")


def timeout(_signum, _frame):
    raise TimeoutError("MCP App protocol suite exceeded 90 seconds")


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(90)
    with tempfile.TemporaryDirectory(prefix="codex-mcp-app-test-") as temp:
        tmp = Path(temp).resolve()
        with client_for(make_history_fixture(tmp)) as client:
            test_protocol(client)
            test_history(client)
        test_resource_override(tmp)
        test_monitor_runtime(tmp)
        test_limits_and_selection(tmp)
    signal.alarm(0)
    print("OK: all MCP App protocol checks passed.")
