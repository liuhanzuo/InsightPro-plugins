
## OpenAI Codex Adapter Notes

- **CLI path**: Execute `python3 <skill_folder>/scripts/insightpro_cli.py ...` (relative to the directory holding this `SKILL.md`).
- **Session continuity & network**: Stop after answering verified lookup outputs for simple search/domain questions. For structured ideation, check `task-status`, carry the active `task_id` / absolute `--task-dir` across turns, and pass prior constraints via `init-task --scope ... --harness codex`. Outbound HTTPS is needed for InsightPro and web cross-checks; if sandbox blocks outbound network, report the error and ask to enable network access (e.g. `-c sandbox_workspace_write.network_access=true`).
- **Native subagents & modes (`spawn_agent`)**:
  - Generate each child prompt with `insightpro_cli.py worker-brief --task-dir <abs_dir> --actor <worker_id> --role <role|custom> [--access shared-write|return-only]`.
  - Use `--access shared-write` when subagents share writable workspace access, or `--access return-only` when running read-only sandboxed subagents (parent persists returned artifacts with `--actor <worker_id>`).
  - Disclose honestly when Codex subagents share a filesystem/sandbox or when host multi-agent/Ultra controls remain active.
- **Explicit validation for structured runs**: Codex public plugins do not run lifecycle hooks automatically, so for structured ideation/multi-agent tasks explicitly run `save-idea` / `save-review`, `validate`, and `export` before delivering deliverables.
