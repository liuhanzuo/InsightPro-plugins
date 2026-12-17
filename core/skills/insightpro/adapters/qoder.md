
## Qoder Adapter Notes

- **CLI path & permissions**: Execute `python3 "${QODER_SKILL_DIR}/scripts/insightpro_cli.py" ...` (or resolve `<skill_folder>/scripts/insightpro_cli.py` relative to the directory holding this `SKILL.md` if `${QODER_SKILL_DIR}` is unset) using the user's normal permission rules (the plugin grants no blanket pre-approval). Alongside `web-search`/`web-fetch`, you may also log Qoder native `WebSearch`/`WebFetch` findings via `register-evidence`.
- **Session continuity**: Answer Direct Lookup queries immediately without creating tasks or Idea Cards. For structured ideation, inspect `task-status` first, retain the active `task_id` / absolute `--task-dir` across turns, and pass `--harness qoder --scope "..."` to `init-task`.
- **Native Subagents (`Agent`) & Worktree Isolation (`--worktree`)**:
  - Do **not** rely on custom plugin `agents/` definitions. Use Qoder's built-in subagents (`general-purpose` for full-tool research/write tasks, `Explore` or `Plan` for read-only inspection).
  - Subagents start fresh and `--worktree` changes cwd: generate every child prompt via `worker-brief --task-dir <abs_dir> --actor <worker_id> --role <role|custom> [--access shared-write|return-only]`. Pass `--access return-only` whenever a read-only subagent or isolated `--worktree` worker lacks write access to `<abs_dir>`, and have the coordinator persist returned artifacts with `--actor <worker_id>`.
- **Validation hook & structured delivery**: Writing inside an authentic `.insightpro/tasks/<id>/(ideas|blueprints|reviews)/*.json` workspace triggers `PostToolUse` (`additionalContext` + `validation/hook-latest.json`). For structured ideation/multi-agent tasks, finish with explicit `validate` and `export`.
