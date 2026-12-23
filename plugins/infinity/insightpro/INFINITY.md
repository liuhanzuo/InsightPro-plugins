# InsightPro Research Skill (Infinity Code)

Read `skills/insightpro/SKILL.md` (or `.claude/skills/insightpro/SKILL.md` via `load_steering`) before starting InsightPro work.

## Tool Access

- **MCP server (`insightpro`)**: Registered via `rap.json` (`type: "mcp_server"`). Through `infinity-mcp-bridge`, call `insightpro_list_tools` to inspect exact parameter schemas, then invoke InsightPro operations via `insightpro_invoke_tool` with `{"tool_name": "insightpro_...", "arguments": {...}}`.
- **Direct Lookup**: Answer library lookup questions immediately via `insightpro_stats`, `insightpro_domains`, `insightpro_overview`, `insightpro_insights`, `insightpro_problems`, `insightpro_semantic`, `insightpro_search`, `insightpro_entry`, and `insightpro_paper`. Do **not** call `insightpro_init_task` or create `.insightpro/tasks/`.
- **Structured Ideation**: Call `insightpro_task_status` first, then `insightpro_init_task` (`harness: "infinity"`), always passing the returned absolute `task_dir` explicitly across calls. Use `insightpro_web_search` and `insightpro_web_fetch` for public literature verification, `insightpro_save_idea` / `insightpro_save_review` for versioned artifacts, `insightpro_validate` (`require_web_crosscheck: true`) for deterministic verification, and `insightpro_export` to render final deliverables.
- **Native Multi-Agent (`native_research`)**: Generate each worker prompt via `insightpro_worker_brief` (`access: "shared-write"`, explicit `task_dir`, distinct `actor`). Spawn independent child threads with `spawn_thread` (`fresh_context: true`, exact `child_of` thread stack). Workers report via `report_to_parent` and call `close_thread` with their own `thread_id`. Never invoke nested CLIs (`infinity -H` or `infinity acp`).
