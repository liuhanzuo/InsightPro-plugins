
## Kimi Code Adapter Notes

- **CLI path & permissions**: Execute `python3 "${KIMI_PLUGIN_ROOT}/skills/insightpro/scripts/insightpro_cli.py" ...` (or resolve `<skill_folder>/scripts/insightpro_cli.py` relative to the directory holding this `SKILL.md` if `${KIMI_PLUGIN_ROOT}` is unset) using the user's normal permission rules. Alongside `web-search`/`web-fetch`, you may log findings from host web tools via `register-evidence`.
- **Session continuity**: Answer Direct Lookup queries immediately without creating tasks or Idea Cards. For structured ideation, inspect `task-status` first, retain the active `task_id` / absolute `--task-dir` across turns, and pass `--harness kimi-code --scope "..."` to `init-task`.
- **Native Subagents (`Agent`)**:
  - Do **not** rely on custom plugin `agents/` definitions. Use Kimi Code's built-in subagents (`coder` for full-tool work, `explore` or `plan` for read-only inspection).
  - Subagents start with isolated contexts: generate every child prompt via `worker-brief --task-dir <abs_dir> --actor <worker_id> --role <role|custom> [--access shared-write|return-only]`. Pass `--access return-only` whenever a read-only subagent lacks write access to `<abs_dir>`, and have the coordinator persist returned artifacts with `--actor <worker_id>`.
- **Validation hook & structured delivery**: Writing inside an authentic `.insightpro/tasks/<id>/(ideas|blueprints|reviews)/*.json` workspace triggers `PostToolUse` (updating `validation/hook-latest.json`, fail-open). In Kimi Code `2.11.0`, the hook appends `[InsightPro Validation]` via `updatedToolOutput` only when the stdin `tool_output` is shorter than 2,000 characters (avoiding truncation of long outputs). For structured ideation and multi-agent tasks, always finish with explicit `validate` and `export`.
