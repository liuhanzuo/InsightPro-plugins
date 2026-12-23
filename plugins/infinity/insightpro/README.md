# InsightPro Plugin for Infinity Code

Integrates the InsightPro research library, evidence ledger, and three-layer validation workflow with [Infinity Code](https://github.com/hydro-project/infinity) using:

1. **Stdio MCP Server (`mcp_server.py`)**: Zero-dependency Python 3.9+ JSON-RPC 2.0 server compatible with `infinity-mcp-bridge` (exposed inside Infinity Code as `insightpro_list_tools` and `insightpro_invoke_tool`).
2. **Steering (`rap-steering-server`)**: `INFINITY.md` and the bundled `skills/insightpro/SKILL.md` (place or symlink into `.claude/skills/insightpro/` in your project root or `~/` for automatic discovery via `list_steering` / `load_steering`).

No third-party Python packages, no custom agent profiles, and no nested CLI invocations (`infinity -H`, `infinity acp`) are used.

## Setup

### 1. Register the MCP Server

Merge `rap.example.json` into `~/.infinity/rap.json` (user-level) or `.infinity/rap.json` (project-level), replacing `/ABS/PATH/TO/plugins/infinity/insightpro/mcp_server.py` with the absolute path on your machine:

```json
{
  "tool_sets": [
    {
      "type": "mcp_server",
      "name": "insightpro",
      "command": [
        "python3",
        "/ABS/PATH/TO/plugins/infinity/insightpro/mcp_server.py"
      ]
    }
  ]
}
```

Ensure `rap-steering-server` and `sandbox-local` are also configured in `rap.json` if you use steering discovery and local workspace tools.

### 2. Enable Steering Discovery

Copy `INFINITY.md` into your project root (or reference it from an existing `INFINITY.md`), and copy or symlink `skills/insightpro/` to `<project>/.claude/skills/insightpro/` (or `~/.claude/skills/insightpro/`). `rap-steering-server` automatically discovers both locations.

## Usage

- **Direct Lookup**: Ask questions directly; Infinity Code invokes `insightpro_stats`, `insightpro_domains`, `insightpro_overview`, `insightpro_insights`, `insightpro_problems`, `insightpro_semantic`, `insightpro_search`, `insightpro_entry`, or `insightpro_paper` without creating `.insightpro/tasks/`.
- **Single-Agent (`strict_single`)**: Initialize a task with `insightpro_init_task` (`mode: "strict_single"`, `harness: "infinity"`), run public literature cross-checks with `insightpro_web_search` and `insightpro_web_fetch`, save Idea Cards with `insightpro_save_idea`, validate via `insightpro_validate` (`require_web_crosscheck: true`), and render deliverables via `insightpro_export`.
- **Native Multi-Agent (`native_research`)**: Generate self-contained worker briefs with `insightpro_worker_brief` (`access: "shared-write"`, explicit absolute `task_dir`, unique `actor`) and delegate via Infinity Code's native `spawn_thread` (`fresh_context: true`, exact `child_of` thread stack). Workers invoke `insightpro_*` MCP tools directly (which run in the daemon's MCP proxy outside per-thread `sandbox-exec`/`bwrap` write restrictions), send results with `report_to_parent`, and finish with `close_thread`. Complete runs with `insightpro_validate` and `insightpro_export`.
