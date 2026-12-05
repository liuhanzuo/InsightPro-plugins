# InsightPro Antigravity (AGY) Rules

Apply these rules only when working on an InsightPro research task (never apply them to unrelated coding tasks):

- Use built-in AGY agents together with the `insightpro` skill; do not create or invoke custom `--agent` profiles.
- Respect the user's configured model, permissions, and quota. Never attempt to switch models or spawn nested CLI processes.
- For Direct Lookup questions, answer directly from verified CLI outputs without creating Idea Cards or exports.
- In single-session requests (`--mode strict_single`), work in the current session without launching subagents or `/swarm` workers (or state honestly if `/swarm` / `/teamwork` is already active).
- In multi-agent workflows (`/swarm`, `/boost`, `/teamwork`, `invoke_subagent`), generate per-worker briefs with `worker-brief` (passing `--access return-only` for read-only workers, or `--access shared-write` with shared `--task-dir` and distinct `--actor <worker_id>`).
- For structured ideation tasks, run deterministic validation (`insightpro_cli.py validate --task-dir <dir> --require-web-crosscheck`) before delivering Idea Cards, and freeze/cite the validated source card version (`ideas/<id>/vNNN.json`) via `save-blueprint` + `validate --blueprint-id` when expanding into a Research Blueprint.
