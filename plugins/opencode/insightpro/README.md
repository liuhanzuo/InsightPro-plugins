# InsightPro for OpenCode (`v0.7.0`)

Zero-dependency OpenCode v2 plugin (`@opencode/plugin`) providing the `insightpro` research skill, bundled Python 3.9+ stdlib Core CLI (`insightpro_cli.py`), and a fail-open `execute.after` artifact validator hook.

## Install

Install directly from Git (OpenCode v2):

```bash
opencode plugin add 'git+https://github.com/liuhanzuo/InsightPro-plugins.git#path:plugins/opencode/insightpro'
```

Or load from a local checkout in `opencode.jsonc`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "plugins": ["./plugins/opencode/insightpro"]
}
```

Standalone skill fallback (without the `execute.after` validation hook): copy `skills/insightpro/` to `.opencode/skills/insightpro/` or `~/.config/opencode/skills/insightpro/`.

## Dependencies, Network & Side Effects

- **Runtime dependencies**: None (zero npm `dependencies`; Python 3.9+ stdlib only). `@opencode/plugin` is provided by the OpenCode v2 host as a peer dependency.
- **Network access**: Read-only HTTPS requests to `https://insightpro-api.einsia.ai` (no API key required) and public scholarly indexes (arXiv, OpenAlex, Crossref, DataCite, Semantic Scholar) when invoked by the user.
- **Local writes**: Only creates/updates task evidence ledgers, cards, reviews, validation reports, and exports under `.insightpro/tasks/<task_id>/` during structured ideation. The `execute.after` hook ignores unrelated `.json` files outside authentic InsightPro task workspaces and fails open.
