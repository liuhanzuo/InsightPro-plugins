
## Claude Code Adapter Notes

- **CLI path & permissions**: Execute `python3 "${CLAUDE_SKILL_DIR}/scripts/insightpro_cli.py" ...` using the user's normal permission rules (the plugin grants no blanket pre-approval). Alongside `web-search`/`web-fetch`, you may also log Claude Code native `WebSearch`/`WebFetch` findings via `register-evidence`.
- **Session continuity**: Answer Direct Lookup queries immediately without creating tasks or Idea Cards. For structured ideation, inspect `task-status` first, retain the active `task_id` / absolute `--task-dir` across turns, and pass `--harness claude-code --scope "..."` to `init-task`.
- **Native Subagents (`Agent`) & Agent Teams**:
  - Do **not** rely on custom plugin agent definitions. Use standard `Agent` subagents (or Agent Teams when enabled by the user).
  - Subagents start fresh without `${CLAUDE_SKILL_DIR}` and `isolation: worktree` changes cwd: generate every child brief via `worker-brief --task-dir <abs_dir> --actor <worker_id> --role <role|custom> [--access shared-write|return-only]`. Pass `--access return-only` when a subagent or worktree lacks write access to `<abs_dir>`, and have the coordinator persist returned artifacts with `--actor <worker_id>`.
- **Validation hook & structured delivery**: Writing inside an authentic `.insightpro/tasks/<id>/(ideas|reviews)/*.json` workspace triggers `PostToolUse` (`additionalContext` + `validation/hook-latest.json`). For structured ideation/multi-agent tasks, finish with explicit `validate` and `export`.
