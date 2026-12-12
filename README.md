# codex-bridge v1.2.1

在 Antigravity 中分析需求、编写任务规格并验收，在本机用 Codex 执行。codex-bridge 通过标准输入输出提供 MCP 服务，使用 Python 标准库，安装和运行均无需 `pip`。派单后立即返回 `job_id`，Codex CLI 在后台执行，Antigravity 可继续对话、查询任务状态或打开侧边栏监控。

Bridge 默认拦截同一 `cwd` 的并发可写任务，并在续做时拦截对同一 `session_id` 的并发派单。该保护覆盖 Bridge 能看到的任务。使用 Codex Desktop 或命令行操作同一会话或目录时，也要安排好写入顺序。Git 项目可在派单时设置 `worktree=true`，让支持该参数的 Codex CLI 在独立工作树执行。

## 版本迭代说明（v1.2.1）

**请通过本地插件注册 Bridge。** 当前 Antigravity 从全局 `~/.gemini/config/mcp_config.json` 加载服务时，会忽略工具的 `_meta`。即使工具调用成功，左侧栏和侧窗格「+」菜单也没有「Codex 监控」，模型还会看到仅供面板使用的 `codex_monitor_snapshot`。

安装器将插件放在 `~/.gemini/config/plugins/codex-bridge/`。Antigravity 将插件中的 `bridge` 服务命名为 `codex-bridge_bridge`，按 `codex_open_monitor` 的 `_meta["com.google.antigravity/ui"].entrypoints` 注册左侧栏（`global`）和侧窗格「+」（`aux_pane`）入口，并按 `_meta.ui.visibility: ["app"]` 对模型隐藏快照工具。

插件和安装器版本为 `v1.2.1`。服务端和监控页面保持 `1.2.0`，因此 `initialize` 返回的 `serverInfo.version` 仍为 `1.2.0`。

在[监控面板](#codex-监控面板)中，队列和任务标题下方会显示模型、推理强度和已记录的任务类型。历史任务或 `codex_resume` 缺少模型或强度时，面板会尝试从本地会话库补全。

### 先选最新一代，再按任务选模型

默认每次派单都读取 `$CODEX_HOME/models_cache.json`。自动选型只考虑公开列出、支持 API 且没有升级替代项的模型。Bridge 按主版本号和次版本号比较代际，在最新一代内优先匹配任务所需的系列。同系列有多个候选时，取 `priority` 数字最小的一个。首选系列缺席时，只在同代按 `priority` 选择。

| 缓存中的可用模型示例 | 编码 `coding` | 设计、验证、审查 |
| --- | --- | --- |
| 6.2 有两个系列，6.3 只有 `astra` | `gpt-6.3-astra` | `gpt-6.3-astra` |
| 6.3 同时有 `sol` 和 `astra` | `gpt-6.3-sol` | `gpt-6.3-astra` |
| 随后新增 6.4 的 `astra` | `gpt-6.4-astra` | `gpt-6.4-astra` |

- `task_type` 可以指定 `coding`、`design`、`verification` 或 `review`。默认 `auto` 将只读任务归为验证，遇到「架构设计」「根因」「验收」等提示词时优先选 `astra`，其余任务按编码处理。`codex_review` 固定按审查派单。
- 传入具体的 `model` 名称可以指定模型。传入 `"latest"` 或 `"auto"` 可为这一单启用动态选型。所有公开模型都缺少可解析版本时，按 `priority` 选择。缓存缺失、损坏或没有可用模型时，省略 `-m`，由 Codex 决定。
- 缓存默认有效期为 6 小时，按 `fetched_at` 计时，时间缺失或无效时用文件修改时间。动态策略启动时会预热，每次派单也会检查缓存。缓存缺失、损坏或过期时，后台运行 `codex debug models`。当前任务使用已读到的内容，后续任务读取刷新结果。每个服务进程同时最多刷新一次，两次尝试至少间隔 300 秒，单次超时 15 秒。刷新失败不影响派单。

### 推理强度与会话续做

`codex_submit`、`codex_fork`、`codex_review` 默认在 `exec` 前传入全局参数 `-c model_reasoning_effort="high"`。常规任务无需传参。复杂根因分析或跨模块攻坚可指定 `reasoning_effort="xhigh"`。传入 `reasoning_effort="config"` 或空字符串时省略 `-c`。

Bridge 会对照所选模型的 `supported_reasoning_levels` 检查请求值，包括 `"max"` 等显式值。若模型不支持，则改用 `default_reasoning_level`。没有默认强度时省略 `-c`。无法查到模型或支持列表时，按请求值传递。

`codex_resume` 默认沿用原会话，两项参数分别控制。只传 `model="latest"` 时重新选型并保留原推理强度，只传 `reasoning_effort="xhigh"` 时保留原模型。单独指定 `task_type` 不会切换模型。

派单返回值、`meta.json`、`codex_job_status` 和 `codex_job_result` 均包含 `model`、`model_source`、`task_type`、`reasoning_effort`、`reasoning_effort_source`、`models_cache_fetched_at`。模型和强度记录 Bridge 实际传入的值。若来源为 `session_inherited`，这些记录中的对应值为 `null`。监控详情的 `meta` 可同时显示继承来源和从会话库查到的值。更多版本记录见 [CHANGELOG.md](CHANGELOG.md)。

## 安装条件

- macOS 或 Linux，Bash，`PATH` 中有 Python 3.9 或更高版本。
- 已安装并登录可用的 `codex` CLI。可用 `codex --version` 检查程序，用 `codex login status` 检查登录状态。按需确认 `codex exec --help` 提供所用的功能，如 `--worktree`。
- 安装 Antigravity。使用侧边栏「Codex 监控」需要 Antigravity 支持 MCP Apps。
- 使用 Git worktree、Git 差异或运行监控测试时需要 `git`。
- 使用预构建监控页面只需前述运行环境。启用写门禁需让 Antigravity 的 Hook 运行环境能找到 `node`。修改并重建监控前端需 Node.js 24 或更高版本及 npm。

## 一键安装

解压后进入发行包根目录，选择所需组件。

```bash
# 默认安装本地插件（MCP 配置、Skill）和 MCP Server
./install.sh

# 附加默认路由规则
./install.sh --with-default-rule

# 附加两个可选增强。也可只传 --with-write-gate
./install.sh --with-default-rule --with-write-gate

./install.sh --help
```

安装器依次在 `PATH`、`~/.local/bin/codex` 和 macOS 的 ChatGPT 应用内置 CLI 路径中查找 Codex。若均未找到，安装仍可继续，`env.CODEX_BIN` 暂填 `~/.local/bin/codex` 的绝对路径。装好并登录 CLI 后，核对该字段指向实际可执行文件。脚本会备份已有配置，再更新自己的配置节点。升级会保留 `jobs/` 和其他 MCP 服务或 Hook 配置。

| 组件 | 安装位置 | 用途 |
| --- | --- | --- |
| MCP Server | `~/.local/share/codex-bridge-mcp/` | 提供工具、后台执行及预构建监控页面 |
| 插件清单与图标 | `~/.gemini/config/plugins/codex-bridge/` 下的 `plugin.json` 和 `assets/logo.svg` | 声明插件名称、版本、图标和建议提示词 |
| MCP 配置节点 | `~/.gemini/config/plugins/codex-bridge/mcp_config.json` 中的 `mcpServers.bridge` | 启动 Bridge 并加载 MCP App 元数据 |
| Skill | `~/.gemini/config/plugins/codex-bridge/skills/codex-bridge/SKILL.md` | 描述触发词、任务规格、派单和验收流程 |
| 默认路由规则（可选） | `~/.gemini/config/plugins/codex-bridge/rules/AGENTS.md` | 默认由 AGY（Antigravity）规划和验收，由 Codex 执行工作区改动与构建测试 |
| 写门禁（可选） | `~/.gemini/config/plugins/codex-bridge/hooks.json` 中的 `codex-bridge-write-gate` | 在命中的 `PreToolUse` 写入工具调用前检查是否放行 |

需要由 AGY 执行时，在当前请求中明确说「单独指定 AGY 执行」或「不用走 Codex」。规则也允许纯只读工作和对话 Artifact，Hook 对匹配的 Artifact 路径和明确豁免口令放行。两项增强分别生效，可按需安装。

安装或修改配置后，重载 MCP 或重启 Antigravity。分别从左侧栏和侧窗格「+」菜单打开「Codex 监控」。也可调用 `codex_list_jobs` 和 `codex_open_monitor`。首次安装后看到空队列属于正常状态。

### 从全局配置升级

- 安装器先备份要改写的配置，在原文件旁生成带时间戳的 `.bak`。全局 MCP 配置只移除 `mcpServers["codex-bridge"]`。其他服务和顶层字段保留，安装器不改动 `~/.gemini/config/config.json`。
- 旧版 `skills/codex-bridge` 目录或符号链接移至 `~/.gemini/config/plugin-backups/codex-bridge-<时间戳>/skills-codex-bridge`，避免重复加载。传入 `--with-default-rule` 时，旧版 `rules/codex-bridge-default.md` 也移到该备份目录。只有需要移动文件时才创建目录。
- 传入 `--with-write-gate` 时，安装器只从全局 `hooks.json` 移除 `codex-bridge-write-gate`。未选的全局规则或门禁会保留并提示。稍后可以带相应参数重装。插件内的规则和门禁使用发行包模板，如有自定义内容，请从备份中按需合并。

## 手动安装

1. 在发行包根目录运行以下命令，将必选文件安装到本机。

   ```bash
   bridge_dir="$HOME/.local/share/codex-bridge-mcp"
   agy_config="$HOME/.gemini/config"

   plugin_dir="$agy_config/plugins/codex-bridge"
   mkdir -p "$bridge_dir/app/src" "$plugin_dir/assets" "$plugin_dir/skills/codex-bridge"
   install -m 644 mcp-server/server.py mcp-server/monitor.html \
     mcp-server/test_server.py mcp-server/test_mcp_app.py "$bridge_dir/"
   install -m 644 mcp-server/app/package.json mcp-server/app/package-lock.json \
     mcp-server/app/build.mjs "$bridge_dir/app/"
   install -m 644 mcp-server/app/src/main.ts mcp-server/app/src/styles.css \
     mcp-server/app/src/template.html "$bridge_dir/app/src/"
   install -m 644 plugin/plugin.json "$plugin_dir/plugin.json"
   install -m 644 plugin/assets/logo.svg "$plugin_dir/assets/logo.svg"
   install -m 644 skill/codex-bridge/SKILL.md "$plugin_dir/skills/codex-bridge/SKILL.md"
   ```

2. 打开 `config/mcp_config.example.json`，将 `<HOME>` 替换成自己的绝对主目录。用 `command -v python3` 和 `command -v codex` 查询实际路径，分别填入 `command` 和 `env.CODEX_BIN`。按需在 `env.PATH` 中加入 Git 与其他命令所在的目录。若 Codex 未在 `PATH` 中，检查 `~/.local/bin/codex`，macOS 上也可检查 `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`。
3. 将调整后的模板保存到插件的 `mcp_config.json`。已有文件先备份，只合并 `mcpServers.bridge`，保留其他服务和顶层键。`env.CODEX_BRIDGE_STATE_DIR` 应指向原运行目录中的 `jobs/`。

   ```bash
   stamp="$(date +%Y%m%d-%H%M%S)"
   config_file="$plugin_dir/mcp_config.json"
   if [ -f "$config_file" ]; then cp -p "$config_file" "$config_file.$stamp.bak"; fi
   # 编辑并保存后执行
   chmod 600 "$config_file"
   python3 -m json.tool "$config_file" >/dev/null
   ```

4. 按需安装默认路由规则。目标文件存在时先建立带时间戳的备份。

   ```bash
   rule_file="$plugin_dir/rules/AGENTS.md"
   mkdir -p "$plugin_dir/rules"
   if [ -f "$rule_file" ]; then cp -p "$rule_file" "$rule_file.$stamp.bak"; fi
   sed -n '/^# /,$p' rules/codex-bridge-default.md > "$rule_file"
   head -n 1 "$rule_file"  # 首行应为 Markdown 标题，无 YAML 头
   ```

5. 按需安装写门禁。先运行 `command -v node`，确认 Antigravity 启动时也能找到 Node.js。`hooks.json` 已存在时先备份，再将 `config/hooks.example.json` 中的顶层 `codex-bridge-write-gate` 键合并到原文件。新建时可直接使用完整示例。保存后用 `python3 -m json.tool` 检查。

   ```bash
   hooks_file="$plugin_dir/hooks.json"
   if [ -f "$hooks_file" ]; then cp -p "$hooks_file" "$hooks_file.$stamp.bak"; fi
   # 合并并保存后执行
   chmod 600 "$hooks_file"
   python3 -m json.tool "$hooks_file" >/dev/null
   ```

6. 如有旧版安装，按[从全局配置升级](#从全局配置升级)中的范围备份并移除重复注册项，移走旧 Skill 及已迁移的规则。重载 MCP 或重启应用，检查左侧栏和侧窗格「+」两个入口。

## 环境变量

在 `~/.gemini/config/plugins/codex-bridge/mcp_config.json` 的 `mcpServers.bridge.env` 下设置环境变量。配置中的路径建议写成绝对路径。

| 变量 | 作用与默认值 |
| --- | --- |
| `CODEX_BIN` | Codex 可执行文件或代理包装脚本的路径。省略时服务先从 `PATH` 查找 `codex`，随后使用 `~/.local/bin/codex`。 |
| `CODEX_HOME` | Codex 本地配置、模型缓存和会话数据目录，默认 `~/.codex`。会话列表优先尝试 `state_5.sqlite`，并按需回退到 `session_index.jsonl`。 |
| `CODEX_BRIDGE_MODEL_STRATEGY` | 默认 `latest`，`auto` 等效。`config` 省略 `-m`，其他非空值用作固定模型名。显式 `model` 优先。 |
| `CODEX_BRIDGE_DEFAULT_REASONING_EFFORT` | 默认 `high`。设为 `config` 或空字符串时省略推理强度参数。单次任务可用 `reasoning_effort` 覆盖。 |
| `CODEX_BRIDGE_MODEL_CACHE_TTL_SEC` | 缓存有效期，以秒为单位。默认 `21600`，非法值和负数回退到默认值。`0` 关闭后台刷新，派单仍读取本地缓存。 |
| `CODEX_BRIDGE_STATE_DIR` | Bridge 任务状态、提示词、事件与结果目录，默认 `~/.local/share/codex-bridge-mcp/jobs`。 |
| `CODEX_BRIDGE_APP_HTML` | 监控 HTML 资源路径，默认读取 `server.py` 同目录的 `monitor.html`。自定义资源须为 UTF-8，大小上限为 10 MiB。 |

## 11 个 MCP 工具

`tools/list` 返回 11 个工具。插件加载后，模型可见其中 10 个，`codex_monitor_snapshot` 仅供 MCP App 调用。参数列中的粗体表示必填。

| 工具 | 用途 | 关键参数 |
| --- | --- | --- |
| `codex_list_sessions` | 查询本机 Codex 会话，定位续做或分叉目标 | `query`、`cwd`、`pinned_only`、`include_archived`、`limit` |
| `codex_submit` | 发起新任务并返回 `job_id` 与 `job_dir` | **`prompt`**、**`cwd`**、`sandbox`、`worktree`、`model`、`task_type`、`reasoning_effort`、`profile`、`images`、`add_dirs`、`ephemeral`、`skip_git_repo_check`、`allow_concurrent_cwd` |
| `codex_resume` | 继续历史会话。省略 `cwd` 时尝试从会话数据库解析 | **`session_id`**、**`prompt`**、`cwd`、`sandbox`、`worktree`、`model`、`task_type`、`reasoning_effort`、`images`、`skip_git_repo_check`、`allow_concurrent_cwd` |
| `codex_fork` | 从历史会话分叉，沿用已有上下文开展独立任务 | **`session_id`**、**`prompt`**、`cwd`、`sandbox`、`worktree`、`model`、`task_type`、`reasoning_effort`、`images`、`skip_git_repo_check`、`allow_concurrent_cwd` |
| `codex_review` | 异步执行只读代码审查 | **`cwd`**、`base`、`commit`、`uncommitted`（默认 `true`）、`prompt`、`model`、`reasoning_effort` |
| `codex_job_status` | 查询状态、耗时、会话 ID、最近事件和 stderr 尾部 | **`job_id`**、`tail_events` |
| `codex_job_result` | 读取结果、最终消息、用量、产物路径和 Git 摘要 | **`job_id`**、`include_git_diff`（默认 `true`） |
| `codex_job_cancel` | 终止运行中的任务进程组并标记取消 | **`job_id`** |
| `codex_list_jobs` | 按创建时间倒序查看近期任务 | `limit`、`status`（`running`、`completed`、`failed`、`cancelled`） |
| `codex_open_monitor` | 打开或更新 Antigravity 的「Codex 监控」MCP App | `job_id`、`limit`、`tab`（`timeline`、`prompt`、`result`、`diff`、`logs`） |
| `codex_monitor_snapshot` | 供 MCP App 读取队列和当前任务详情 | `job_id`、`limit`、`status`、`tail_events`、`include_git_diff` |

`codex_submit`、`codex_resume` 与 `codex_fork` 默认使用 `workspace-write`。纯分析可设 `sandbox="read-only"`。只有在写入范围明确、任务彼此独立时才设置 `allow_concurrent_cwd=true`。`codex_review` 选定审查范围时按 `base`、`commit`、`uncommitted` 的顺序取第一个生效值。只传自定义审查提示且不指定 Git 范围时，设 `uncommitted=false`。

## 双轨工作流

### Track A · 异步派单与监控

适用于日常代码修改、重构、调试、测试和代码审查。

1. 在 Antigravity 说「交给 Codex 做」「让 Codex 跑测试」或「生成 Codex 指令并执行」。让 AGY 先整理目标、允许改动的文件、限制和验收命令。
2. AGY 使用 `codex_submit` 启动任务。收到 `job_id` 后，查看 `<job_dir>/prompt.md` 并打开 `codex_open_monitor(job_id=...)`。
3. 通过面板或 `codex_job_status` 跟踪状态。结束后从 `codex_job_result` 获取结果，按任务规格查阅实际改动并独立验收。任务需要中止时，调用 `codex_job_cancel`。

继续已有工作可以说「列出跟这个仓库有关的 Codex 会话，接着上次的任务做」。先由 `codex_list_sessions` 找到对应的 `session_id` 与 `cwd`，再调用 `codex_resume`。当数据库无法解析目录时，显式传入 `cwd`。如果希望沿用会话上下文另做一次实验，可用 `codex_fork`。同一会话续做期间，请在 Desktop 和 CLI 中暂停向它发消息。

隔离改动可以说「交给 Codex 在这个 Git 仓库的独立 worktree 里改解析器，只跑解析器的测试」。向 `codex_submit` 传入实际仓库的 `cwd`、任务 `prompt` 和 `worktree=true`。结果返回后，以 CLI 记录的工作树路径查阅实际改动。监控 Diff 读取的是 Bridge 任务记录中的 `cwd`，验收工作树变更时请核对实际路径。

### Track B · Codex Desktop 监督执行

适用于高风险改动、大型工程任务、关键操作，或需要人工接管的工作。AGY 先准备可审阅的 `task-spec.md`，写明目标、允许改动的文件、约束、验收命令及回退要求，并给出文件绝对路径。用户在 Codex Desktop 打开目标项目，使用该文件作为执行指令，监督运行或在需要时接管。执行完将结果交回 Antigravity，按任务规格做独立验收。

## 「Codex 监控」面板

发行包提供预构建的 MCP App。可从左侧栏、侧窗格「+」菜单或通过 `codex_open_monitor` 打开「Codex 监控」。指定 `job_id` 定位到某个任务，指定 `tab="logs"` 可直接查看日志。面板可筛选任务状态、切换任务和手动刷新，运行中的任务会定时刷新。

| 视图 | 内容 |
| --- | --- |
| Timeline | 模型和推理强度及各自来源、任务类型（如有）、最近的会话启动和执行事件 |
| Prompt | 派单提示词和 `prompt.md` 路径 |
| Result | 最终消息、任务状态、用量及结果文件路径 |
| Diff | 任务目录的 Git 状态及差异，过长内容在界面中截断 |
| Logs | stderr 尾部、事件日志和任务产物路径 |

切换标签页时，标题下方始终保留已知信息，例如「模型 `gpt-6.3-astra`」「推理 `high`（高）」「类型 验证」。窄屏可在任务下拉列表中查看简写。复核请求和附加摘要也会带上模型与推理强度。

`codex_open_monitor` 和 `codex_monitor_snapshot` 的 `jobs[]` 仅返回非空的 `model`、`reasoning_effort`、`task_type`。监控优先使用任务记录，缺少模型或强度时按会话 ID 只读查询 `$CODEX_HOME/state_5.sqlite` 的 `threads` 表。续做任务可用 `target_session_id` 查询。补全只影响显示，不回写任务文件。已有来源（如 `session_inherited`）会保留，原先没有来源的补全项标记为 `session_db`。

同一会话切换过模型或强度时，补全值反映会话库当前记录，可能与历史执行时不同。查不到值时，「实时进度」显示「默认配置」。三项均未知时，标题下方隐藏这组信息。

自定义界面时，修改 `mcp-server/app/src/`，在仓库外的构建目录准备 `app/` 源码和依赖。使用 Node.js 24 或更高版本，在已有依赖的 `app/` 下运行 `node build.mjs` 即可离线生成上一层的 `monitor.html`。将新文件安装到 Server 同目录，或通过 `CODEX_BRIDGE_APP_HTML` 指向构建产物，再重载 Antigravity。

## 离线自检

在发行包根目录执行以下命令，三个脚本都应返回退出码 0。

```bash
python3 test_install.py
python3 mcp-server/test_server.py
python3 mcp-server/test_mcp_app.py
```

测试在临时目录创建模拟 CLI、模型缓存、会话索引和任务记录，结束后自动清理。无需登录或预先生成任务，也不会刷新真实模型缓存或改写历史任务。

- `test_install.py` 在临时 HOME 中模拟 Codex 和 Node.js，检查插件安装、可选组件、旧版迁移、备份和重复安装。它按生成的配置启动服务，通过 stdio 检查两个入口和快照可见性。实际菜单显示需在 Antigravity 中核对。
- `test_server.py` 检查同代路由、参数与元数据、续做保护、后台刷新和并发控制。刷新测试会暂停模拟 CLI，确认当前任务可以先完成，再检查下一单是否切换到新模型。
- `test_mcp_app.py` 检查 11 个工具、监控资源、历史与续做任务的会话库补全、筛选、截断及 Git 差异。50 条任务压测覆盖有无运行信息两种情况，打开响应须小于 80,000 字节，快照须小于 650,000 字节。若同目录存在 `server.py.bak-20261203`，还会比对 9 个原工具的必填项与原属性。

## 代理、升级与常见问题

- **左侧栏和侧窗格「+」菜单找不到「Codex 监控」，或模型能调用快照工具？** 检查全局 `~/.gemini/config/mcp_config.json` 是否仍注册了 `codex-bridge`。当前 Antigravity 会忽略全局服务的工具 `_meta`。在发行包根目录重新运行 `./install.sh` 迁移注册，确认服务名为 `codex-bridge_bridge`，重载 MCP 或重启应用。原始 `tools/list` 仍会包含快照工具，这是正常的。
- **Antigravity 找不到服务或工具。** 使用 `python3 -m json.tool ~/.gemini/config/plugins/codex-bridge/mcp_config.json >/dev/null` 检查 JSON，确认 `mcpServers.bridge` 中的 `command`、`args[0]` 均有效，然后重载 MCP 或重启 Antigravity。
- **派单报 `Failed to launch Codex CLI`。** 检查 `env.CODEX_BIN` 是否为可执行文件的绝对路径，在终端验证该文件的 `--version` 和 `login status`。使用版本管理器安装 CLI 时，切换版本后重新核对路径。
- **终端能连 Codex，Antigravity 派单时超时。** 图形应用的子进程可能没有继承终端的代理环境。可编写包装脚本，在其中设置本机代理并用 `exec` 转发全部参数，再将 `env.CODEX_BIN` 指向该脚本。以下端口和 CLI 路径是示例，请按本机配置调整并执行 `chmod +x`。

  ```bash
  #!/usr/bin/env bash
  export HTTPS_PROXY="http://127.0.0.1:7890"
  export HTTP_PROXY="$HTTPS_PROXY"
  exec "$HOME/.local/bin/codex" "$@"
  ```

- **入口可见，面板无法加载。** 确认运行目录中的 `monitor.html` 存在。若设置了 `CODEX_BRIDGE_APP_HTML`，检查它是否指向有效的 UTF-8 HTML。也可用 `codex_job_status` 和 `codex_job_result` 查看进度和结果。
- **续做找不到会话或提示占用。** 检查 `CODEX_HOME` 与目标 `session_id`，必要时显式给出 `cwd`。如有同一会话或同目录的运行中任务，等待结束或先取消。新建任务需并行改动时，可在支持的 Git 仓库里选择 `worktree=true`。
- **写门禁没有生效。** 确认插件目录的 `hooks.json` 包含 `codex-bridge-write-gate`，并检查 `node` 是否在 Antigravity 的 Hook 环境 `PATH` 中。终端通过版本管理器找到的 `node` 路径可能需要另行配置给应用。修改后重启 Antigravity。
- **升级。** 用新发行包重新执行安装命令。现有 `jobs/` 会保留。安装会重建 `mcpServers.bridge` 节点，如配置过模型策略、推理强度、缓存有效期、代理包装、独立状态目录或自定义 HTML，请从带时间戳的 `.bak` 中取回对应字段。重载 Antigravity 后再派单。

## 卸载

1. 在 Antigravity 中检查运行中任务，等待结束或调用 `codex_job_cancel`，再停止或退出应用。
2. 将 `~/.gemini/config/plugins/codex-bridge/` 整个目录移到插件目录之外备份，插件中的 MCP 服务、Skill、规则和门禁随之停用。如有其他自定义服务或 Hook，先将它们迁到仍会加载的配置中。
3. 若升级时保留了全局规则或门禁，按需备份并移走 `~/.gemini/config/rules/codex-bridge-default.md`，或只删除全局 `hooks.json` 中的 `codex-bridge-write-gate`。旧版全局 MCP 注册若仍存在，只移除 `mcpServers["codex-bridge"]`。保留其他条目和 `plugin-backups/`。
4. 在 `~/.local/share/codex-bridge-mcp/` 中移除 `server.py`、`monitor.html`、`test_server.py`、`test_mcp_app.py` 及 `app/`。保留 `jobs/` 或自定义任务目录。若要清理历史，请在确认备份后单独处理。
5. 重启 Antigravity，确认 Bridge 工具和两个「Codex 监控」入口已移除。
