
## ZCode Adapter Notes

- **CLI path & permissions**: Execute `python3 "${ZCODE_PLUGIN_ROOT}/skills/insightpro/scripts/insightpro_cli.py" ...` (or resolve `<skill_folder>/scripts/insightpro_cli.py` relative to the directory holding this `SKILL.md` if `${ZCODE_PLUGIN_ROOT}` is unset) using the user's normal permission rules. Alongside `web-search`/`web-fetch`, you may log findings from host web tools via `register-evidence`.
- **Session continuity**: Answer Direct Lookup queries immediately without creating tasks or Idea Cards. For structured ideation, inspect `task-status` first, retain the active `task_id` / absolute `--task-dir` across turns, and pass `--harness zcode --scope "..."` to `init-task`.
- **Native Subagents (`Agent` / `Task`)**:
  - Do **not** rely on custom plugin `agents/` definitions. Use ZCode's built-in subagents (`Agent` / `Task`).
  - Subagents start fresh: generate every child prompt via `worker-brief --task-dir <abs_dir> --actor <worker_id> --role <role|custom> [--access shared-write|return-only]`. Pass `--access return-only` whenever a worker lacks shared write access to `<abs_dir>`, and have the coordinator persist returned artifacts with `--actor <worker_id>`.
- **Validation hook & structured delivery**: `hooks/hooks.json` is auto-discovered and validates writes inside authentic `.insightpro/tasks/<id>/(ideas|blueprints|reviews)/*.json` workspaces via `PostToolUse` (`additionalContext` + `validation/hook-latest.json`). For structured ideation and multi-agent tasks, finish with explicit `validate` and `export`.
