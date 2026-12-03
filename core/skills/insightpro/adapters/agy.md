
## Antigravity (AGY) Adapter Notes

- **CLI path**: Execute `python3 <skill_folder>/scripts/insightpro_cli.py ...` where `<skill_folder>` is the directory containing this `SKILL.md`.
- **Workflow & session continuity**: Stop after answering verified lookup results for simple domain/paper questions. For structured research, check `task-status` first, keep track of the selected `task_id` / absolute `--task-dir` across turns, and pass prior session constraints via `init-task --scope`.
- **Native multi-agent (`/swarm`, `/boost`, `/teamwork`, `invoke_subagent`)**:
  - Use `worker-brief --task-dir <abs_dir> --actor <member> --role <role|custom>` to hand off assignments (preserving `scope` and domains).
  - For shared writable workers (`workspace: "inherit"` or shared task path), use `--access shared-write` so shards land cleanly in `<abs_dir>/evidence/shards/<member>.jsonl`.
  - For read-only workers or isolated branches without write access to `<abs_dir>`, pass `--access return-only` and have the coordinator persist returned findings/cards with `--actor <member>`. Note that AGY's built-in `research` subagent runs read-only without network access (ideal for offline card critique or local workspace synthesis), whereas workers performing live InsightPro API or web lookups should use `self` (`workspace: "inherit"` with `--access shared-write`, or `workspace: "branch"` with `--access return-only`).
- **Hook & completion**: A `PostToolUse` hook automatically checks edits inside authentic `.insightpro/tasks/<id>/(ideas|reviews)/` workspaces and writes `validation/hook-latest.json`; for structured ideation/multi-agent runs, run `validate` and `export` before final delivery.
