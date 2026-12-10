#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
用法：./install.sh [--with-default-rule] [--with-write-gate]

默认安装 MCP Server 和 Antigravity Skill。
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
mcp_path = config_dir / "mcp_config.json"
hooks_path = config_dir / "hooks.json"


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
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        target = path.with_name(f"{path.name}.{stamp}.bak")
        atomic_write(target, original, 0o600)
        print(f"已备份 {target}")


try:
    mcp, original_mcp = read_config(mcp_path)
    servers = mcp.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"mcpServers 必须是对象：{mcp_path}")
    template = json.loads((package / "config/mcp_config.example.json").read_bytes())
    bridge = template["mcpServers"]["codex-bridge"]
    bridge["command"] = os.path.abspath(sys.executable)
    bridge["args"] = [str(server_dir / "server.py")]
    bridge_env = bridge["env"]
    bridge_env["CODEX_BIN"] = codex_bin
    bridge_env["CODEX_BRIDGE_STATE_DIR"] = str(server_dir / "jobs")
    fallback_path = bridge_env["PATH"].replace("<HOME>", str(home)).split(os.pathsep)
    shell_path = [entry for entry in os.get_exec_path() if os.path.isabs(entry)]
    bridge_env["PATH"] = os.pathsep.join(dict.fromkeys([fallback_path[0], *shell_path, *fallback_path[1:]]))
    servers["codex-bridge"] = bridge
    mcp_payload = encode_config(mcp)

    if with_gate:
        hooks, original_hooks = read_config(hooks_path)
        example = json.loads((package / "config/hooks.example.json").read_bytes())
        hooks["codex-bridge-write-gate"] = example["codex-bridge-write-gate"]
        hooks_payload = encode_config(hooks)

    server_files = (
        "server.py", "monitor.html", "test_server.py", "test_mcp_app.py",
        "app/package.json", "app/package-lock.json", "app/build.mjs",
        "app/src/main.ts", "app/src/styles.css", "app/src/template.html",
    )
    files = [(package / "mcp-server" / name, server_dir / name) for name in server_files]
    skill_file = "skills/codex-bridge/SKILL.md"
    files.append((package / "skill/codex-bridge/SKILL.md", config_dir / skill_file))
    rule_file = "rules/codex-bridge-default.md"
    rule_path = config_dir / rule_file
    if with_rule:
        files.append((package / rule_file, rule_path))

    jobs = (server_dir / "jobs").resolve()
    targets = [target for _, target in files] + [mcp_path]
    if with_gate:
        targets.append(hooks_path)
    for target in targets:
        if (target.parent.resolve() / target.name).is_relative_to(jobs):
            raise ValueError(f"安装目标指向任务目录：{target}")

    copies = [(target, source.read_bytes()) for source, target in files]
    backup(mcp_path, original_mcp)
    if with_rule and rule_path.exists():
        backup(rule_path, rule_path.read_bytes())
    if with_gate:
        backup(hooks_path, original_hooks)

    for target, content in copies:
        atomic_write(target, content, 0o644)
    atomic_write(mcp_path, mcp_payload, 0o600)
    if with_gate:
        atomic_write(hooks_path, hooks_payload, 0o600)
except (OSError, ValueError, KeyError, TypeError) as exc:
    sys.exit(f"安装失败：{exc}")

print(f"已安装 codex-bridge v1.1.0 到 {server_dir}")
print(f"已写入 MCP 配置 {mcp_path}")
PY

printf '\n请在 Antigravity 中重载 MCP 或重启应用，再调用 codex_list_jobs 或 codex_open_monitor。\n'
printf '自检：cd %q && python3 test_server.py && python3 test_mcp_app.py\n' "$HOME/.local/share/codex-bridge-mcp"
printf '首次安装时，请按 README 的离线自检步骤为监控测试创建临时样例。\n'
printf '可选参数：--with-default-rule 启用默认路由，--with-write-gate 启用写门禁。\n'
