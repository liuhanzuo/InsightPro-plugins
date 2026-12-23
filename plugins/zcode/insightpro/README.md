# InsightPro for ZCode (`v0.7.0`)

[中文文档](./README_CN.md)

Zero-dependency ZCode plugin bundling the `insightpro` research skill, Python 3.9+ stdlib Core CLI (`insightpro_cli.py`), and an auto-discovered `PostToolUse` process hook for validating InsightPro task artifacts.

## Trigger

Ask ZCode to look up InsightPro domains/insights/problems/papers, invoke `$insightpro`, or request structured research ideation and literature novelty checks.

## Install & Verify

```bash
zcode plugins marketplace add /absolute/path/to/InsightPro-plugins --scope user
zcode plugins install insightpro@insightpro --scope user
zcode plugins enable insightpro@insightpro --scope user
zcode plugins validate /absolute/path/to/InsightPro-plugins/plugins/zcode/insightpro --json
```

(Or add `https://github.com/liuhanzuo/InsightPro-plugins` via **Plugin Marketplace → New**.)

## Dependencies, Permissions, Network & Side Effects

- **Dependencies**: Python 3.9+ standard library only (zero third-party runtime packages).
- **Permissions**: Follows ZCode's normal tool/command permission rules; declares no blanket pre-approval or MCP servers.
- **Network access**: Read-only HTTPS requests to `https://insightpro-api.einsia.ai` (no API key required) and public scholarly indexes (arXiv, OpenAlex, Crossref, DataCite, Semantic Scholar) when invoked by the user.
- **Local side effects**: Writes task evidence ledgers, Idea Cards, reviews, validation reports, and exports only under `.insightpro/tasks/<task_id>/` during structured ideation. The `PostToolUse` hook ignores unrelated files outside authentic InsightPro workspaces and writes only `validation/hook-latest.json` inside the active task directory.
