
## DeepSeek Harness (DSH) Adapter Notes

- **Skill path & CLI**: Execute the exact `cli_path` (`python3 "<skill_dir>/scripts/insightpro_cli.py" ...`) printed under **Resolved DSH Runtime Paths** (or `resourceBase`). Uses Python 3.9+ stdlib only.
- **Session continuity**: Answer Direct Lookup questions directly from verified CLI outputs without creating tasks. For structured ideation, run `task-status` first, track the active `task_id` / absolute `--task-dir` across turns, and pass `--harness dsh --scope "..."` to `init-task`.
- **Native orchestration (`subagent` / `workflow` / Team mode)**:
  - Before invoking DSH `subagent`, `workflow`, or Team mode (`team_task_*` / messaging tools exposed when Team mode is active), generate each child prompt with `worker-brief --task-dir <abs_dir> --actor <worker_id> --role <role|custom> [--access shared-write|return-only]`.
  - Pass `--access return-only` when a worker lacks shared write access to `<abs_dir>`, letting the parent coordinator persist returned findings/cards with `--actor <worker_id>`.
- **Explicit validation for structured runs**: For structured ideation and multi-agent tasks, explicitly run `save-idea` / `save-review`, `validate`, and `export` to generate `outputs/IDEAS.json`, `IDEA.md`, `SEARCH_LOG.md`, and `SUMMARY.md`.
