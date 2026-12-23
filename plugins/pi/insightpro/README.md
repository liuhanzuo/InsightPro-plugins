# InsightPro for Pi (`v0.8.0`)

Zero-dependency Pi package (`pi-plugin-insightpro`) providing the `insightpro` research skill (`/skill:insightpro`), bundled Python 3.9+ stdlib Core CLI (`insightpro_cli.py`), and a fail-open `tool_result` artifact validator extension.

## Install

Install from Git:

```bash
pi install git:github.com/liuhanzuo/InsightPro-plugins
```

Or install from a local checkout:

```bash
pi install ./plugins/pi/insightpro
```

Inspect installed packages with `pi list`. Invoke the skill explicitly with `/skill:insightpro` (or let Pi load it on demand from the skill directory).

## Behavior & Delegation Model

- **Direct Lookup**: Queries live counts (`stats`), domains, insights, open problems, and source papers without creating `.insightpro/tasks/` or Idea Cards.
- **Single-session default (`strict_single`)**: Pi core ships with 4 default active tools (`read`, `write`, `edit`, `bash`) and intentionally omits built-in sub-agents. Use `--mode strict_single --harness pi` natively.
- **Community sub-agent extensions**: `--mode native_research` with `worker-brief` can delegate only when the user installs a community sub-agent extension (e.g., `pi-subagents`). This package never bundles custom `agents/*.md` profiles and never spawns nested `pi -p` processes.
- **`tool_result` validation extension**: `extensions/insightpro.js` inspects successful `write` and `edit` calls targeting `.insightpro/tasks/<task_id>/(ideas|blueprints|reviews)/*.json`, runs `hooks/validate_artifact.py` (fail-open, preserving any `structuredContent`), and appends an `[InsightPro Validation]` summary block. Unrelated JSON files are ignored without spawning Python.

## Dependencies, Network & Side Effects

- **Runtime dependencies**: None (zero npm `dependencies`, zero `peerDependencies`; Python 3.9+ stdlib only).
- **Network access**: Read-only HTTPS requests to `https://insightpro-api.einsia.ai` (no API key required) and public scholarly indexes (arXiv, OpenAlex, Crossref, DataCite, Semantic Scholar) when invoked by the user.
- **Local writes**: Only creates/updates task evidence ledgers, cards, reviews, validation reports, and exports under `.insightpro/tasks/<task_id>/` during structured ideation.
