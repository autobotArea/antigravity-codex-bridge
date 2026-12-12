#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
用法：./install.sh [--with-default-rule] [--with-write-gate]

默认安装 Antigravity 插件（MCP 配置和 Skill）及本地 MCP Server。
  --with-default-rule  安装 AGY 规划验收、Codex 执行的默认路由规则
  --with-write-gate    安装工作区写入门禁，需要 Node.js
  --help, -h           显示用法
EOF
}

with_default_rule=0
with_write_gate=0
for arg in "$@"; do
  case "$arg" in
    --with-default-rule) with_default_rule=1 ;;
    --with-write-gate) with_write_gate=1 ;;
    --help|-h) usage; exit 0 ;;
    *) printf '未知参数：%s\n' "$arg" >&2; usage >&2; exit 2 ;;
  esac
done

if ! python_bin="$(command -v python3)"; then
  printf '需要 Python 3.9 或更高版本，请先安装 python3 并将它加入 PATH。\n' >&2
  exit 1
fi
if [[ "$with_write_gate" == 1 ]] && ! command -v node >/dev/null 2>&1; then
  printf '写门禁需要 Node.js。请将 node 加入 PATH，或省略 --with-write-gate 后重试。\n' >&2
  exit 1
fi

codex_bin="$(command -v codex || true)"
local_codex="$HOME/.local/bin/codex"
desktop_codex='/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex'
if [[ -z "$codex_bin" ]]; then
  if [[ -f "$local_codex" && -x "$local_codex" ]]; then
    codex_bin="$local_codex"
  elif [[ -f "$desktop_codex" && -x "$desktop_codex" ]]; then
    codex_bin="$desktop_codex"
  else
    codex_bin="$local_codex"
    printf '未找到 Codex CLI，配置将暂用 %s。请安装并登录后核对 MCP 配置的 env.CODEX_BIN。\n' "$codex_bin" >&2
  fi
fi

package_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
"$python_bin" - "$package_dir" "$HOME" "$codex_bin" "$with_default_rule" "$with_write_gate" <<'PY'
import datetime
import json
import os
from pathlib import Path
import re
import sys
import tempfile

if sys.version_info < (3, 9):
    sys.exit("需要 Python 3.9 或更高版本，请检查 PATH 中的 python3。")

package = Path(sys.argv[1])
home = Path(sys.argv[2]).resolve()
codex_bin = os.path.abspath(sys.argv[3])
with_rule = sys.argv[4] == "1"
with_gate = sys.argv[5] == "1"
server_dir = home / ".local/share/codex-bridge-mcp"
config_dir = home / ".gemini/config"
plugin_dir = config_dir / "plugins/codex-bridge"
mcp_path = plugin_dir / "mcp_config.json"
hooks_path = plugin_dir / "hooks.json"
gate_key = "codex-bridge-write-gate"
stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def read_config(path):
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    try:
        data = json.loads(original)
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"无法解析 JSON：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ValueError(f"JSON 根节点必须是对象：{path}")
    return data, original


def mcp_servers(data, path):
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"mcpServers 必须是对象：{path}")
    return servers


def encode_config(data):
    return (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def atomic_write(path, content, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def backup(path, original):
    if original is not None:
        target = path.with_name(f"{path.name}.{stamp}.bak")
        if os.path.lexists(target):
            raise FileExistsError(f"备份已存在：{target}")
        atomic_write(target, original, 0o600)
        print(f"已备份 {target}")


try:
    manifest = (package / "plugin/plugin.json").read_bytes()
    version = json.loads(manifest)["version"]
    mcp, original_mcp = read_config(mcp_path)
    servers = mcp_servers(mcp, mcp_path)
    template = json.loads((package / "config/mcp_config.example.json").read_bytes())
    bridge = template["mcpServers"]["bridge"]
    bridge["command"] = os.path.abspath(sys.executable)
    bridge["args"] = [str(server_dir / "server.py")]
    bridge_env = bridge["env"]
    bridge_env["CODEX_BIN"] = codex_bin
    bridge_env["CODEX_BRIDGE_STATE_DIR"] = str(server_dir / "jobs")
    fallback_path = bridge_env["PATH"].replace("<HOME>", str(home)).split(os.pathsep)
    shell_path = [entry for entry in os.get_exec_path() if os.path.isabs(entry)]
    bridge_env["PATH"] = os.pathsep.join(dict.fromkeys([fallback_path[0], *shell_path, *fallback_path[1:]]))
    servers["bridge"] = bridge
    # Validate and serialize all config changes before replacing any files.
    configs = [(mcp_path, original_mcp, encode_config(mcp))]

    if with_gate:
        hooks, original_hooks = read_config(hooks_path)
        example = json.loads((package / "config/hooks.example.json").read_bytes())
        hooks[gate_key] = example[gate_key]
        configs.append((hooks_path, original_hooks, encode_config(hooks)))

    legacy_mcp = config_dir / "mcp_config.json"
    global_mcp, original = read_config(legacy_mcp)
    global_servers = mcp_servers(global_mcp, legacy_mcp)
    if "codex-bridge" in global_servers:
        del global_servers["codex-bridge"]
        configs.append((legacy_mcp, original, encode_config(global_mcp)))

    legacy_hooks = config_dir / "hooks.json"
    try:
        global_hooks, original = read_config(legacy_hooks)
    except (OSError, ValueError):
        if with_gate:
            raise
        print(f"无法检查全局写门禁，已保留 {legacy_hooks}。", file=sys.stderr)
    else:
        if gate_key in global_hooks:
            if with_gate:
                del global_hooks[gate_key]
                configs.append((legacy_hooks, original, encode_config(global_hooks)))
            else:
                print(f"已保留全局 {gate_key}。可加 --with-write-gate 重新安装以迁入插件。")

    server_files = (
        "server.py", "monitor.html", "test_server.py", "test_mcp_app.py",
        "app/package.json", "app/package-lock.json", "app/build.mjs",
        "app/src/main.ts", "app/src/styles.css", "app/src/template.html",
    )
    copies = [(server_dir / name, (package / "mcp-server" / name).read_bytes()) for name in server_files]
    copies.extend([
        (plugin_dir / "plugin.json", manifest),
        (plugin_dir / "assets/logo.svg", (package / "plugin/assets/logo.svg").read_bytes()),
        (plugin_dir / "skills/codex-bridge/SKILL.md", (package / "skill/codex-bridge/SKILL.md").read_bytes()),
    ])
    moves = []
    legacy_skill = config_dir / "skills/codex-bridge"
    if os.path.lexists(legacy_skill):
        moves.append((legacy_skill, "skills-codex-bridge"))

    rule_file = "rules/codex-bridge-default.md"
    legacy_rule = config_dir / rule_file
    rule_path = plugin_dir / "rules/AGENTS.md"
    if with_rule:
        rule = (package / rule_file).read_text(encoding="utf-8")
        rule = re.sub(r"\A---\n.*?^---\n(?:[ \t]*\n)*", "", rule, count=1, flags=re.M | re.S)
        copies.append((rule_path, rule.encode("utf-8")))
        if os.path.lexists(legacy_rule):
            moves.append((legacy_rule, "codex-bridge-default.md"))
    elif os.path.lexists(legacy_rule):
        print(f"已保留全局规则 {legacy_rule}。可加 --with-default-rule 重新安装以迁入插件。")

    backup_dir = config_dir / "plugin-backups" / f"codex-bridge-{stamp}"
    jobs = (server_dir / "jobs").resolve()
    targets = [path for path, _ in copies] + [path for path, _, _ in configs]
    if moves:
        targets.append(backup_dir)
        targets.extend(source for source, _ in moves)
    for target in targets:
        # replace/rename operate on the final link itself, but follow parent links.
        destination = target.parent.resolve() / target.name
        if destination.is_relative_to(jobs) or jobs.is_relative_to(destination):
            raise ValueError(f"安装目标指向任务目录：{target}")

    for path, original, _ in configs:
        backup(path, original)
    if with_rule and rule_path.exists():
        backup(rule_path, rule_path.read_bytes())

    for target, content in copies:
        atomic_write(target, content, 0o644)
    for path, _, payload in configs:
        atomic_write(path, payload, 0o600)
    if moves:
        backup_dir.mkdir(mode=0o700, parents=True)
        for source, name in moves:
            source.rename(backup_dir / name)
        print(f"旧版文件已移至 {backup_dir}")
except (OSError, ValueError, KeyError, TypeError) as exc:
    sys.exit(f"安装失败：{exc}")

print(f"已安装 codex-bridge v{version}")
print(f"插件目录：{plugin_dir}")
print(f"运行目录：{server_dir}")
print(f"已写入 MCP 配置 {mcp_path}")
PY

printf '\n请在 Antigravity 中重载 MCP 或重启应用，在左侧栏和侧窗格「+」菜单中打开「Codex 监控」。\n'
printf '离线自检：cd %q && python3 test_install.py && python3 mcp-server/test_server.py && python3 mcp-server/test_mcp_app.py\n' "$package_dir"
printf '可选参数：--with-default-rule 启用默认路由，--with-write-gate 启用写门禁。\n'
