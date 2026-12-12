---
name: codex-bridge
description: >-
  Delegate coding, refactoring, debugging, test execution, and repository tasks to the local Codex CLI
  via the asynchronous `codex-bridge` MCP server or a user-led Codex Desktop session after Antigravity
  finishes analyzing and designing the task specification. Use when the user says "交给 Codex 做", "让 Codex 跑/改/执行",
  "生成 Codex 指令并执行", "接着我之前的 Codex 会话做", "列出 Codex 会话", or wants Antigravity to plan/review
  and Codex to execute.
---

# Codex Bridge Workflow (Antigravity Analyzes, Codex Executes)

Use Antigravity for requirement analysis, architecture design, task specification, and final verification. Choose the execution track below. The `codex-bridge` MCP tools are `codex_list_sessions`, `codex_submit`, `codex_resume`, `codex_fork`, `codex_review`, `codex_job_status`, `codex_job_result`, `codex_job_cancel`, `codex_list_jobs`, and `codex_open_monitor`.

## Prompt Transparency & Dual-Track Mode (Track A vs Track B)

- **Prompt transparency.** Before each Codex dispatch, show the user the task goal, scope, constraints, and acceptance checks. For MCP jobs, share the absolute `prompt.md` path from `<job_dir>/prompt.md` as soon as the dispatch returns `job_id` and `job_dir`. For Desktop execution, share the absolute path to the `task-spec.md` that serves as the execution prompt before handoff.
- **Track A (default).** Use async MCP dispatch for routine and small-to-medium tasks. Immediately call `codex_open_monitor(job_id=...)` so the Antigravity side pane shows progress, the prompt, and artifacts. Antigravity independently verifies the result through read-only inspection and acceptance checks.
- **Track B.** Use this track for high-risk changes, heavy engineering, critical server operations, or when the user wants to supervise execution and be able to take over. Antigravity prepares a reviewable `task-spec.md` with the approved scope and verification steps. The user starts Codex Desktop from that contract and supervises the run there. Return to Antigravity for independent read-only acceptance and closure.

## 1. Analyze & Draft a Structured Task Spec

Before calling Codex, inspect the relevant files read-only and align with the user on a clear, unambiguous specification. Structure the prompt sent to Codex with:
- **Goal**: What problem to solve or feature to build.
- **Target Scope & Files**: Exact directories/files to read or modify (avoid vague open-ended prompts).
- **Technical Constraints & Forbidden Edits**: Interfaces, conventions, and what must NOT be touched.
- **Acceptance Criteria & Verification**: Exact test, build, or lint commands Codex must run before finishing.
- **Codex Skills (Optional)**: If the task should use a Codex-only skill (e.g., `$my-custom-skill`) or canonical skill in `~/.codex/skills/`, instruct Codex explicitly using `$<skill-name>`.

## 2. Choose the Session Mode

1. **Fresh Task (`codex_submit`)**: Use for new, self-contained tasks in a target `cwd`.
2. **Continue a Long-Running Session (`codex_list_sessions` -> `codex_resume`)**:
   - Call `codex_list_sessions` (optionally filtering by `query`, `cwd`, or `pinned_only=true`) to locate the thread `id` and `cwd`.
   - If multiple sessions match, confirm with the user before resuming.
   - Warn the user **not** to send messages to that same thread in the Codex desktop/CLI UI concurrently while Antigravity is running `codex_resume` on it.
3. **Branch Without Polluting Original Context (`codex_fork`)**:
   - Use when the user wants to reuse accumulated background context from a long-running Codex thread for a one-off or experimental task without altering the original thread history.
4. **Read-Only Code Review (`codex_review`)**:
   - Use to have Codex review `--uncommitted`, `--base`, or `--commit` changes in `read-only` sandbox.

### Model and reasoning choices (v1.2.0)

- Leave `task_type="auto"` on submit, fork, or resume when the intent is clear. Set `coding` for implementation, `design` for architecture and root cause analysis, `verification` for acceptance checks, or `review` for a review prompt. The dedicated `codex_review` tool already selects review mode and does not take `task_type`.
- Omit `model` for automatic routing on new jobs. Coding prefers `sol` and the other task types prefer `astra` within the newest available generation. Use a specific model only when the task calls for it.
- Keep the default `high` reasoning effort on submit, fork, and review. Reserve `reasoning_effort="xhigh"` for complex root cause investigations or difficult changes spanning multiple modules. Check `reasoning_effort_source` in the receipt for a fallback to the model default.
- On `codex_resume`, omit both `model` and `reasoning_effort` to preserve the session. Override them independently. Use `model="latest"` to reselect a model based on `task_type`. Setting `task_type` alone keeps the original model.

## 3. Shared Workspace Safety Rules

- **Strict Turn-Taking on Same `cwd`**: While a writable `codex-bridge` job (`sandbox != "read-only"` and `worktree == false`) is `running`, Antigravity **MUST NOT** edit files or run mutating git commands in that same `cwd`. Read-only inspection is fine.
- **Use `worktree=true` for Isolation**: For risky refactors, multi-file experiments, or when parallel edits are needed in the same repository, pass `worktree=true` so Codex runs in a managed Git worktree without touching the active working tree.
- Do not bypass the MCP concurrent-write guard (`allow_concurrent_cwd=true`) unless intentionally running independent tasks in non-overlapping subdirectories.

## 4. Async Monitoring & Review Loop

1. After `codex_submit` / `codex_resume` / `codex_fork` / `codex_review`, record the returned `job_id`, share the absolute `<job_dir>/prompt.md` path, and immediately call `codex_open_monitor(job_id=...)` to open or update the right-side `Codex 监控` pane.
2. Poll `codex_job_status` periodically, with a few seconds between checks. Keep one outstanding check per job and use the existing `job_id` until it reaches a terminal state.
3. If scope changes or a job stalls, call `codex_job_cancel` first.
4. Once `status` is `completed`, `failed`, or `cancelled`, call `codex_job_result(job_id=..., include_git_diff=true)` and inspect the available `last_message`, `artifacts`, and `git` summary.
5. **Verify Before Accepting**: Inspect the actual `git diff` / modified files and run acceptance checks independently if needed. If issues remain, send concrete, line-referenced review feedback back via `codex_resume(session_id=<codex_session_id>, prompt=...)`.
