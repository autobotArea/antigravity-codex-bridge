#!/usr/bin/env python3
"""Exercise the installer and the installed MCP server offline in disposable homes."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parent
FLAGS = ("--with-default-rule", "--with-write-gate")
GATE = "codex-bridge-write-gate"


def read_json(path):
    return json.loads(path.read_bytes())


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class InstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bridge home ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.config = self.home / ".gemini/config"
        self.plugin = self.config / "plugins/codex-bridge"
        self.runtime = self.home / ".local/share/codex-bridge-mcp"
        self.bin = self.home / "bin"
        self.bin.mkdir()
        for name in ("codex", "node"):
            stub = self.bin / name
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)
        self.env = {
            "HOME": str(self.home),
            "TMPDIR": str(self.home),
            "PATH": os.pathsep.join([str(self.bin), str(Path(sys.executable).parent), os.defpath]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }

    def install(self, *flags, expected=0):
        proc = subprocess.run(
            ["./install.sh", *flags], cwd=ROOT, env=self.env, timeout=20,
            capture_output=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        return proc.stdout + proc.stderr

    def check_backup(self, path, original):
        backups = list(path.parent.glob(path.name + ".*.bak"))
        self.assertEqual(len(backups), 1, backups)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)

    def test_fresh_install(self):
        output = self.install()
        for value in ("v1.2.1", str(self.plugin), str(self.runtime), "Codex 监控"):
            self.assertIn(value, output)
        for name in (
            "server.py", "monitor.html", "test_server.py", "test_mcp_app.py",
            "app/package.json", "app/package-lock.json", "app/build.mjs",
            "app/src/main.ts", "app/src/styles.css", "app/src/template.html",
        ):
            self.assertEqual((self.runtime / name).read_bytes(), (ROOT / "mcp-server" / name).read_bytes(), name)
        for target, source in (
            ("plugin.json", "plugin/plugin.json"),
            ("assets/logo.svg", "plugin/assets/logo.svg"),
            ("skills/codex-bridge/SKILL.md", "skill/codex-bridge/SKILL.md"),
        ):
            self.assertEqual((self.plugin / target).read_bytes(), (ROOT / source).read_bytes(), target)
        manifest = read_json(self.plugin / "plugin.json")
        self.assertEqual(manifest["name"], "codex-bridge")
        self.assertEqual(manifest["version"], "1.2.1")
        self.assertEqual(manifest["logo"], "assets/logo.svg")
        for name in ("mcp_config.json", "hooks.json", "config.json", "skills", "rules", "plugin-backups"):
            self.assertFalse((self.config / name).exists(), name)
        self.assertFalse((self.plugin / "rules").exists())
        self.assertFalse((self.plugin / "hooks.json").exists())
        path = self.plugin / "mcp_config.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        servers = read_json(path)["mcpServers"]
        self.assertEqual(set(servers), {"bridge"})
        bridge = servers["bridge"]
        self.assertTrue(os.path.samefile(bridge["command"], sys.executable))
        self.assertEqual(bridge["args"], [str(self.runtime / "server.py")])
        env = bridge["env"]
        self.assertEqual(env["CODEX_BIN"], str(self.bin / "codex"))
        self.assertEqual(env["CODEX_BRIDGE_STATE_DIR"], str(self.runtime / "jobs"))
        self.assertNotIn("<HOME>", env["PATH"])
        self.assertIn(str(self.bin), env["PATH"].split(os.pathsep))
        self.assertIn(str(self.home / ".local/bin"), env["PATH"].split(os.pathsep))
        self.probe(bridge)

    def probe(self, bridge):
        requests = [
            {"id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-11-25",
                "clientInfo": {"name": "installer-test", "version": "1"},
                "capabilities": {"extensions": {
                    "com.google.antigravity/ui": {"entrypoints": ["aux_pane", "global"]},
                }},
            }},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
        ]
        proc = subprocess.run(
            [bridge["command"], *bridge["args"]], cwd=self.home,
            env={**self.env, **bridge["env"], "CODEX_BRIDGE_MODEL_CACHE_TTL_SEC": "0"},
            input="".join(json.dumps({"jsonrpc": "2.0", **item}) + "\n" for item in requests),
            capture_output=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        init, listed = map(json.loads, proc.stdout.splitlines())
        self.assertEqual(init["result"]["serverInfo"]["version"], "1.2.0")
        tools = {tool["name"]: tool["_meta"] for tool in listed["result"]["tools"] if "_meta" in tool}
        entries = tools["codex_open_monitor"]["com.google.antigravity/ui"]["entrypoints"]
        self.assertCountEqual([(e["type"], e["title"]) for e in entries],
                              [("global", "Codex 监控"), ("aux_pane", "Codex 监控")])
        self.assertEqual(tools["codex_monitor_snapshot"]["ui"]["visibility"], ["app"])

    def test_optional_components(self):
        self.install(*FLAGS)
        rule = (self.plugin / "rules/AGENTS.md").read_text(encoding="utf-8")
        self.assertFalse(rule.startswith("---"))
        self.assertTrue(rule.startswith("# 默认执行路由：AGY 规划验收，Codex 统一执行\n"))
        hooks = self.plugin / "hooks.json"
        self.assertEqual(stat.S_IMODE(hooks.stat().st_mode), 0o600)
        self.assertEqual(read_json(hooks)[GATE], read_json(ROOT / "config/hooks.example.json")[GATE])
        self.assertFalse((self.config / "hooks.json").exists())
        self.assertFalse((self.config / "plugin-backups").exists())

    def test_legacy_migration(self):
        mcp = self.config / "mcp_config.json"
        hooks = self.config / "hooks.json"
        other = {"command": "other"}
        write_json(mcp, {"mcpServers": {"codex-bridge": {}, "other-mcp": other}, "extra": True})
        write_json(hooks, {GATE: {}, "other-hook": {"PreToolUse": []}})
        untouched = self.config / "config.json"
        write_json(untouched, {"keep": True})
        skill = self.config / "skills/codex-bridge"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_bytes(b"old skill")
        rule = self.config / "rules/codex-bridge-default.md"
        rule.parent.mkdir()
        rule.write_bytes(b"old rule")
        job = self.runtime / "jobs/job-1/meta.json"
        write_json(job, {"id": "job-1"})
        before = {p: p.read_bytes() for p in (mcp, hooks, job, untouched)}
        self.install(*FLAGS)
        self.assertEqual(read_json(mcp), {"mcpServers": {"other-mcp": other}, "extra": True})
        self.assertEqual(read_json(hooks), {"other-hook": {"PreToolUse": []}})
        for path in (mcp, hooks):
            self.check_backup(path, before[path])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        backup, = (self.config / "plugin-backups").glob("codex-bridge-*")
        self.assertEqual((backup / "skills-codex-bridge/SKILL.md").read_bytes(), b"old skill")
        self.assertEqual((backup / rule.name).read_bytes(), b"old rule")
        for path in (rule, skill):
            self.assertFalse(os.path.lexists(path))
        for path in (job, untouched):
            self.assertEqual(path.read_bytes(), before[path])
        env = read_json(self.plugin / "mcp_config.json")["mcpServers"]["bridge"]["env"]
        self.assertEqual(env["CODEX_BRIDGE_STATE_DIR"], str(self.runtime / "jobs"))

    def test_reinstall(self):
        self.install(*FLAGS)
        mcp = self.plugin / "mcp_config.json"
        hooks = self.plugin / "hooks.json"
        rule = self.plugin / "rules/AGENTS.md"
        data = read_json(mcp)
        data["extra"] = 1
        data["mcpServers"]["other-mcp"] = {"command": "other"}
        write_json(mcp, data)
        write_json(hooks, {**read_json(hooks), "other-hook": {}})
        before = {p: p.read_bytes() for p in (mcp, hooks, rule)}
        self.install(*FLAGS)
        for path, original in before.items():
            self.check_backup(path, original)
        for path in (mcp, hooks):
            self.assertEqual(read_json(path), json.loads(before[path]))
        self.assertEqual(rule.read_bytes(), before[rule])
        self.assertFalse((self.config / "plugin-backups").exists())

    def test_unselected_options_stay_global(self):
        hooks = self.config / "hooks.json"
        write_json(hooks, {GATE: {"custom": True}})
        rule = self.config / "rules/codex-bridge-default.md"
        rule.parent.mkdir(parents=True)
        rule.write_bytes(b"custom")
        before = hooks.read_bytes()
        output = self.install()
        self.assertIn("已保留全局规则", output)
        self.assertIn(f"已保留全局 {GATE}", output)
        self.assertEqual(hooks.read_bytes(), before)
        self.assertEqual(rule.read_bytes(), b"custom")
        self.assertFalse((self.config / "plugin-backups").exists())
        self.assertFalse(list(self.config.glob("*.bak")))

    def test_invalid_config_stops_before_migration(self):
        mcp = self.config / "mcp_config.json"
        write_json(mcp, {"mcpServers": {"codex-bridge": {}}})
        original = mcp.read_bytes()
        hooks = self.config / "hooks.json"
        hooks.write_bytes(b"{")
        skill = self.config / "skills/codex-bridge"
        skill.mkdir(parents=True)
        self.assertIn("无法解析 JSON", self.install(*FLAGS, expected=1))
        self.assertEqual(mcp.read_bytes(), original)
        self.assertEqual(hooks.read_bytes(), b"{")
        self.assertTrue(skill.is_dir())
        self.assertFalse(self.plugin.exists())
        self.assertFalse(self.runtime.exists())
        self.assertFalse((self.config / "plugin-backups").exists())

    def test_dangling_skill_link_and_jobs_guard(self):
        skill = self.config / "skills/codex-bridge"
        skill.parent.mkdir(parents=True)
        skill.symlink_to("missing-skill")
        jobs = self.runtime / "jobs"
        jobs.mkdir(parents=True)
        self.plugin.mkdir(parents=True)
        assets = self.plugin / "assets"
        assets.symlink_to(jobs)
        self.assertIn("任务目录", self.install(expected=1))
        self.assertEqual(list(jobs.iterdir()), [])
        self.assertTrue(skill.is_symlink())
        assets.unlink()
        self.install()
        backup, = (self.config / "plugin-backups").glob("codex-bridge-*")
        self.assertFalse(os.path.lexists(skill))
        self.assertEqual(os.readlink(backup / "skills-codex-bridge"), "missing-skill")


if __name__ == "__main__":
    unittest.main(verbosity=2)
