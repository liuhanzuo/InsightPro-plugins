# InsightPro Plugin for Cursor

Zero-dependency Cursor plugin (IDE + Cursor CLI `agent`) connecting your session to the public read-only [InsightPro](https://lab.einsia.ai/insightpro) AI research library with actor-sharded evidence ledgers and 3-layer deterministic validation.

## Install

### Cursor CLI (`agent` / `cursor-agent`)

Try directly without installing:

```bash
agent --plugin-dir ./plugins/cursor/insightpro
```

Or add the repository marketplace (`agent plugin marketplace`):

```bash
agent plugin marketplace add https://github.com/liuhanzuo/InsightPro-plugins
```

### Cursor IDE

Install from the marketplace via `/add-plugin`, or copy `plugins/cursor/insightpro/` to `~/.cursor/plugins/local/insightpro/`.

## What Is Included

- `skills/insightpro/SKILL.md` + bundled Python 3.9+ stdlib Core CLI (`skills/insightpro/scripts/insightpro_cli.py`)
- `rules/insightpro.mdc` (`alwaysApply: false` — applies only to InsightPro research tasks)
- `hooks/hooks.json` (`afterFileEdit` validation via `${CURSOR_PLUGIN_ROOT}/hooks/validate_artifact.py`, fail-open)
- Zero third-party dependencies, zero custom `agents/` profiles, and zero nested CLI calls

## Hooks Note for Headless CLI Runs

Some Cursor CLI builds skip plugin-bundled lifecycle hooks during headless `agent -p` execution, and `afterFileEdit` is observational (it updates `validation/hook-latest.json` but may not surface `additional_context` back into the model loop). If mirroring the hook into project-level `.cursor/hooks.json`, **replace `${CURSOR_PLUGIN_ROOT}` with the concrete path to `plugins/cursor/insightpro`** (because `${CURSOR_PLUGIN_ROOT}` is only populated for plugin-bundled hooks), and add `"matcher": "Write|Edit|StrReplace|MultiEdit"` if registering under `postToolUse` (both payload shapes are supported by `hooks/validate_artifact.py`). Regardless of hook mode, finish structured ideation and multi-agent runs with explicit `validate --require-web-crosscheck` and `export`.
