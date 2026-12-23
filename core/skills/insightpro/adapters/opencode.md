
## OpenCode Adapter Notes

- **Skill path & CLI**: Execute the exact `cli_path` (`python3 "<skill_dir>/scripts/insightpro_cli.py" ...`) printed under **Resolved OpenCode Runtime Paths** (or resolve `<skill_folder>/scripts/insightpro_cli.py` relative to the directory holding this `SKILL.md` when copied standalone into `.opencode/skills/insightpro/`). Uses Python 3.9+ stdlib only.
- **Session continuity**: Answer Direct Lookup questions directly from verified CLI outputs without creating tasks. For structured ideation, run `task-status` first, track the active `task_id` / absolute `--task-dir` across turns, and pass `--harness opencode --scope "..."` to `init-task`.
- **Native subagents & parallel orchestration**:
  - Do **not** rely on custom plugin `agents/*.md` definitions. Use OpenCode's built-in `build` / `plan` agents and background `subagent` (`@general`) delegation.
  - Subagents start with a fresh session context: generate every child prompt via `worker-brief --task-dir <abs_dir> --actor <worker_id> --role <role|custom> [--access shared-write|return-only]`.
  - Pass `--access return-only` when a read-only or isolated-worktree worker lacks shared write access to `<abs_dir>`, and let the parent coordinator persist returned findings/cards with `--actor <worker_id>`.
- **Validation hook & structured delivery**: When loaded as an OpenCode v2 plugin, `execute.after` automatically validates written InsightPro task JSON artifacts (`write` / `edit` / `patch`) inside authentic `.insightpro/tasks/<id>/(ideas|blueprints|reviews)/*.json` workspaces and appends a concise validation summary (fail-open). For structured ideation and multi-agent tasks, finish with explicit `validate` and `export`.
