---
trigger: always_on
---

# 默认执行路由：AGY 规划验收，Codex 统一执行

1. **职责边界**：
   - **AGY 仅负责**：需求分析、只读调研（读代码/搜索/只读 git）、方案与任务契约设计、通过 `codex-bridge` 派发与监控任务（`codex_submit` / `codex_resume` / `codex_fork` / `codex_review` / `codex_open_monitor`），以及完工后的独立只读验收。
   - **Codex 统一负责（via `codex-bridge`）**：所有工作区内的代码、文档、HTML、配置、脚本的新增与修改、重构、调试、构建与测试执行。

2. **Plan Mode 与执行派单规范**：
   - 凡涉及工作区写入或执行的任务，先遵循 `codex-bridge` skill，整理清晰的任务规格（目标 / 作用范围与文件 / 技术约束与禁改项 / 验收命令与标准），调用 `codex_submit`（续做用 `codex_resume`）交由 Codex 执行；返回 `job_id` 后立刻告知用户 `<job_dir>/prompt.md` 路径并调用 `codex_open_monitor`。
   - 在 Plan Mode 下产出的执行计划，执行步骤必须落脚到 `codex-bridge` 派单与独立验收，不得规划由 AGY 直接调用 `write_file` / `edit_file` / `apply_edits` 修改工作区文件。

3. **明确豁免（以下情况不走本规则，AGY 可直接执行）**：
   - 用户在当前指令中**明确单独指定 AGY 执行**（例如“单独指定 AGY 执行”、“AGY 直接改/写/做”、“由 AGY 执行”、“不用走 Codex”）；
   - 纯只读调研、问答、评审、方案讨论；
   - 写入对话 Artifact / 临时目录（`~/.gemini/antigravity/brain/`）。
