# InsightPro Native Plugins

**Turn your coding agent into a grounded AI research partner — zero dependencies, native plugins for Antigravity, OpenAI Codex, Claude Code, Cursor, OpenCode, DeepSeek Harness, Kimi Code, ZCode, Qoder, Pi, and Infinity.**

![GitHub Clones](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fliuhanzuo%2FInsightPro-plugins%2Fstats%2Fbadges%2Fclones.json&style=flat-square) ![Repo Views](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fliuhanzuo%2FInsightPro-plugins%2Fstats%2Fbadges%2Fviews.json&style=flat-square) ![License: MIT](https://img.shields.io/badge/license-MIT-1f2328?style=flat-square)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/liuhanzuo/InsightPro-plugins@stats/charts/downloads-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="https://cdn.jsdelivr.net/gh/liuhanzuo/InsightPro-plugins@stats/charts/downloads-light.svg" />
  <img alt="InsightPro cumulative clones and downloads chart" src="https://cdn.jsdelivr.net/gh/liuhanzuo/InsightPro-plugins@stats/charts/downloads-light.svg" width="820" height="320" />
</picture>

<!-- Phase 2: uncomment once USAGE_STATS_URL is configured on the repository
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/liuhanzuo/InsightPro-plugins@stats/charts/usage-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="https://cdn.jsdelivr.net/gh/liuhanzuo/InsightPro-plugins@stats/charts/usage-light.svg" />
  <img alt="InsightPro cumulative API calls chart" src="https://cdn.jsdelivr.net/gh/liuhanzuo/InsightPro-plugins@stats/charts/usage-light.svg" width="820" height="320" />
</picture>
-->

> **Why InsightPro Plugins?**
> - **105k+ distilled insights & open problems**, **256k+ source papers** across **856 AI domains** via [`insightpro-api.einsia.ai`](https://insightpro-api.einsia.ai) — no API key required.
> - **One zero-dep Core** (Python 3.9+ stdlib only, no nested orchestrators) packaged natively for **Antigravity (`agy`)**, **OpenAI Codex (`codex`)**, **Claude Code (`claude-code`)**, **Cursor (`cursor`)**, **OpenCode (`opencode`)**, **DeepSeek Harness (`dsh`)**, **Kimi Code (`kimi-code`)**, **ZCode (`zcode`)**, **Qoder (`qoder`)**, **Pi (`pi`)**, and **Infinity (`infinity`)**, with actor-sharded evidence ledgers, 3-layer deterministic validation, and local `--kb` SQLite/FTS5 federation.

`InsightPro-plugins` provides one shared scientific **Core** packaged with thin host-native **Adapters** for:

- **Antigravity (`agy`)** — `plugins/agy/insightpro`
- **OpenAI Codex (`codex`)** — `plugins/codex/insightpro`
- **Claude Code (`claude-code`)** — `plugins/claude-code/insightpro`
- **Cursor (`cursor`)** — `plugins/cursor/insightpro`
- **OpenCode (`opencode`)** — `plugins/opencode/insightpro`
- **DeepSeek Harness (`dsh`)** — `plugins/dsh/insightpro`
- **Kimi Code (`kimi-code`)** — `plugins/kimi-code/insightpro`
- **ZCode (`zcode`)** — `plugins/zcode/insightpro`
- **Qoder (`qoder`)** — `plugins/qoder/insightpro`
- **Pi (`pi`)** — `plugins/pi/insightpro`
- **Infinity Code (`infinity`)** — `plugins/infinity/insightpro`

It connects your active coding/research session to the public read-only [InsightPro](https://lab.einsia.ai/insightpro) research library (`https://insightpro-api.einsia.ai`, no API key required) plus public scholarly indexes (arXiv, OpenAlex, Crossref, DataCite, Semantic Scholar), while maintaining an immutable actor-sharded evidence ledger and 3-layer validation.

---

## Install & Quickstart

Repository: `https://github.com/liuhanzuo/InsightPro-plugins` (default branch `main`, `v0.9.0`).

### Antigravity (`agy`)

**Workspace discovery (`.agents/plugins.json`)**: Cloning or opening this repository in Antigravity automatically discovers `plugins/agy/insightpro` via `.agents/plugins.json`. Install locally, or validate the local plugin, its release archive, or the GitHub subfolder directly:

```bash
agy plugin install ./plugins/agy/insightpro
agy plugin validate ./plugins/agy/insightpro --strict --json
agy plugin validate ./.antigravity-plugin/dist/insightpro.zip --strict --json
agy plugin validate https://github.com/liuhanzuo/InsightPro-plugins/tree/main/plugins/agy/insightpro --strict --json
```

**AGY marketplace catalog (`.antigravity-plugin/marketplace.json`)**: Lists `insightpro` (`source.type = "archive"`, pinned by SHA-256 to `.antigravity-plugin/dist/insightpro.zip` and served from the matching GitHub Release `v0.9.0` asset), and validates via:

```bash
agy plugin validate .antigravity-plugin/marketplace.json --strict --json
```

For manual installation into any workspace, copy or link `plugins/agy/insightpro` into `.agents/plugins/insightpro` (or user config). Includes `SKILL.md`, `hooks.json` (`PostToolUse` artifact validation), and InsightPro-scoped `rules/AGENTS.md`. Note that AGY's built-in `research` subagent runs read-only without network access (ideal for offline critique/synthesis), whereas live InsightPro API or web lookups should use `self`.

### OpenAI Codex (`codex`)

From a repo checkout (or directly from GitHub):

```bash
codex plugin marketplace add .
# Or directly from GitHub:
# codex plugin marketplace add liuhanzuo/InsightPro-plugins
codex plugin add insightpro@insightpro
```

InsightPro API and public web lookups require outbound HTTPS (`https://insightpro-api.einsia.ai`, arXiv, OpenAlex, Crossref, DataCite). Enable network access when running inside a write sandbox:

```bash
codex exec --sandbox workspace-write -c sandbox_workspace_write.network_access=true "..."
```

### Claude Code (`claude-code`)

Directly from GitHub (or from a local repo checkout with `claude plugin marketplace add .`):

```bash
claude plugin marketplace add liuhanzuo/InsightPro-plugins
claude plugin install insightpro@insightpro
```

Or try directly without installing:

```bash
claude --plugin-dir ./plugins/claude-code/insightpro
```

### Cursor (`cursor` / `agent`)

Targets **Cursor IDE** and **Cursor CLI (`agent` / `cursor-agent`)** via `.cursor-plugin/plugin.json` and `.cursor-plugin/marketplace.json` (strictly conforming to `cursor/plugins` schemas). Try directly in Cursor CLI or add the marketplace:

```bash
agent --plugin-dir ./plugins/cursor/insightpro
agent plugin marketplace add https://github.com/liuhanzuo/InsightPro-plugins
```

In Cursor IDE, install via `/add-plugin` or copy `plugins/cursor/insightpro/` to `~/.cursor/plugins/local/insightpro/`. Includes `SKILL.md`, task-scoped `rules/insightpro.mdc` (`alwaysApply: false`), and `hooks/hooks.json` (`afterFileEdit` validation via `${CURSOR_PLUGIN_ROOT}`). Note that headless `agent -p` runs require Cursor login (`agent login` or `CURSOR_API_KEY`; no custom OpenAI base URL override in CLI).

### DeepSeek Harness (`dsh`)

**DSH Plugin Market Index (`.dsh/plugin-market-index.json`)**: Ships a Format 1 plugin market index conforming to `@deepseek-ai/dsh-plugin-market-index` with pinned commit SHA, version metadata, and `engines.dsh`. Enable DSH's experimental **Custom plugin indexes** bundle and add this index URL in Discover:

```text
https://raw.githubusercontent.com/liuhanzuo/InsightPro-plugins/main/.dsh/plugin-market-index.json
```

**Local profile install**: Install the Cordis ESM bundle directly into an active DSH profile (`--profile <name>`, e.g. `tui` or `headless`):

```bash
dsh plugin --profile tui add ./plugins/dsh/insightpro
```

Verify registration via `dsh --profile tui --dump-config` (the same works with `--profile headless`). The bundle registers a zero-dependency Cordis `SkillProvider` (`dsh-insightpro`) exposing the skill and resolved `cli_path` / `references_dir`.

### OpenCode (`opencode`)

Targets **OpenCode v2** (`@opencode/plugin`) with a zero-dependency ESM plugin registering the `insightpro` skill and a fail-open `execute.after` artifact validator (`write` / `edit` / `patch`). Install directly from Git:

```bash
opencode plugin add 'git+https://github.com/liuhanzuo/InsightPro-plugins.git#path:plugins/opencode/insightpro'
```

Or register locally in `opencode.jsonc`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "plugins": ["./plugins/opencode/insightpro"]
}
```

### Kimi Code (`kimi-code`)

Install directly from GitHub via the TUI `/plugins` command (or browse `.kimi-code/marketplace.json`):

```text
/plugins install https://github.com/liuhanzuo/InsightPro-plugins/tree/main/plugins/kimi-code/insightpro
/plugins marketplace https://raw.githubusercontent.com/liuhanzuo/InsightPro-plugins/main/.kimi-code/marketplace.json
```

Includes `kimi.plugin.json`, `SKILL.md`, `PostToolUse` artifact validation (`Write|Edit`), and built-in subagent guidance (`coder`, `explore`, `plan`).

### ZCode (`zcode`)

Add this repository in **Plugin Marketplace → New** (or via CLI):

```bash
zcode plugins marketplace add /absolute/path/to/InsightPro-plugins --scope user
zcode plugins install insightpro@insightpro --scope user
zcode plugins enable insightpro@insightpro --scope user
zcode plugins validate ./plugins/zcode/insightpro --json
```

Includes `.zcode-plugin/plugin.json` (with `en` + `zh-CN` `description_i18n`), `.zcode-plugin/marketplace.json`, `SKILL.md`, bilingual plugin READMEs, and an auto-discovered `PostToolUse` process hook (`hooks/hooks.json` via `${ZCODE_PLUGIN_ROOT}`).

### Qoder (`qodercli`)

Targets **Qoder CLI** (`qodercli`; Qoder IDE and Qoder Desktop share `.qoder-plugin/` discovery, which Qoder prioritizes ahead of `.claude-plugin/`, though `PostToolUse` hook validation here is wired and tested for `qodercli` `Write|Edit` + `additionalContext`). Install directly from GitHub (or from a local repo checkout with `qodercli plugins marketplace add .`):

```bash
qodercli plugins marketplace add liuhanzuo/InsightPro-plugins
qodercli plugins install insightpro@insightpro
```

Validate or try locally without installing:

```bash
qodercli plugins validate ./plugins/qoder/insightpro --strict --json
qodercli --plugin-dir ./plugins/qoder/insightpro
```

Includes `SKILL.md`, `hooks/hooks.json` (`PostToolUse` artifact validation via `${QODER_PLUGIN_ROOT}`), and native Qoder subagent guidance (`general-purpose`, `Explore`, `Plan`, `--worktree`). Note that headless `qodercli -p` execution and custom BYOK model testing require signing in to Qoder (`qodercli login` or `QODER_PERSONAL_ACCESS_TOKEN`).

### Pi (`pi`)

Targets **Pi** (`@earendil-works/pi-coding-agent`) with a zero-dependency Pi package bundling `SKILL.md` (`/skill:insightpro`) and a pure ESM `tool_result` extension (`extensions/insightpro.js`) that validates written/edited task JSON artifacts fail-open without dropping `structuredContent`. Install directly from GitHub or locally:

```bash
pi install git:github.com/liuhanzuo/InsightPro-plugins
# Or from a local checkout:
pi install ./plugins/pi/insightpro
pi list
```

Pi core intentionally ships with 4 tools (`read`, `write`, `edit`, `bash`) and no built-in sub-agent tool, so `strict_single` is the native default. Users who install a community sub-agent extension (such as `pi-subagents`) can also pass `worker-brief` prompts to it.

### Infinity Code (`infinity`)

Targets **Infinity Code** (`hydro-project/infinity`) via a zero-dependency Python 3.9+ stdlib stdio MCP server (`plugins/infinity/insightpro/mcp_server.py`, 22 tools including sandbox-safe `insightpro_read_task_artifact`) paired with `INFINITY.md` steering for `rap-steering-server`. Add the MCP entry from `plugins/infinity/insightpro/rap.example.json` to `~/.infinity/rap.json` (or project `.infinity/rap.json`):

```json
{
  "tool_sets": [
    {
      "type": "mcp_server",
      "name": "insightpro",
      "command": ["python3", "/absolute/path/to/plugins/infinity/insightpro/mcp_server.py"]
    }
  ]
}
```

Copy or link `plugins/infinity/insightpro/INFINITY.md` (and optionally `skills/insightpro/` under `.claude/skills/insightpro/`) into your project or `~/` so `rap-steering-server` exposes the workflow. Native multi-agent runs use Infinity's built-in `spawn_thread` (`fresh_context: true`), `report_to_parent`, `close_thread`, and `squash_sandbox`.

---

## Single-Agent vs. Native Multi-Agent Workflows

InsightPro adapts to how you invoke the host harness without taking over your session, model, permissions, or quota:

1. **Direct Lookup**: Domain discovery (`domains`), mechanism/problem inspection (`semantic`, `search`, `entry`), and paper lookup (`paper`, `papers`) answer directly from verified outputs—no Idea Card boilerplate or export is forced.
2. **Single-Session / Strict Single Ideation**: Initialize a workspace with `init-task`, run 3-checkpoint API + public literature cross-checks (`web-search`, `web-citing`, `web-fetch`), save Idea Cards (`save-idea`), run 3-layer deterministic checks (`validate`), and export (`export`).
3. **Harness-Native Multi-Agent**: Use AGY `/swarm` / `/teamwork` / `invoke_subagent` (including AGY Orchestrator `Plan → Execute` models), Codex `spawn_agent` (including `gpt-6.2-sol` / `ultra` multi-thread runs), Claude `Agent` / Agent Teams, Cursor built-in subagents, OpenCode background `subagent` / `@general`, DSH `subagent` / `workflow` / Team mode, Kimi Code built-in `Agent` (`coder`, `explore`, `plan`), ZCode built-in `Agent` / `Task`, Qoder built-in `Agent` (`general-purpose`, `Explore`, `Plan`) / `--worktree`, or Infinity Code `spawn_thread` (`fresh_context: true`, `report_to_parent`, `close_thread`). Pi core omits built-in sub-agents and defaults to `strict_single` (community extensions like `pi-subagents` can consume `worker-brief` prompts). Coordinators build self-contained child prompts with `worker-brief`:
   - `--access shared-write`: Workers sharing writable storage log directly into isolated `evidence/shards/<actor>.jsonl` shards and locked `ideas/<id>/vNNN.json` versions.
   - `--access return-only`: Read-only or isolated-worktree workers run queries read-only and return structured JSON findings/drafts via native messaging for the parent coordinator to persist with `--actor` attribution and validate.

---

## Build & Use a Local Knowledge Base (`--kb`)

Build fast, low-cost local InsightPro SQLite knowledge bases (currently supported on **macOS and Linux**) from your own downloaded papers for domains not yet covered by the remote library—then query them directly via `--kb` or combine them with the public library via `--federate`.

- **Supported inputs (`--input <path>`, repeatable)**: `.pdf` files, LaTeX source directories or `.tar.gz` / `.tgz` / `.tar` / `.gz` / `.zip` archives (including arXiv `/e-print/` bundles), and optional `.bib` / `.jsonl` sidecar metadata.
- **CLI path**: Run commands with `python3 core/insightpro_cli.py` from a repo checkout (or `python3 scripts/insightpro_cli.py` inside an installed plugin skill directory). Full details live in [`core/skills/insightpro/references/local-kb.md`](https://github.com/liuhanzuo/InsightPro-plugins/blob/main/core/skills/insightpro/references/local-kb.md).

### Option A — Direct LLM API Build (`kb build`)

Uses zero-dependency stdlib HTTP against OpenAI Responses, OpenAI Chat Completions, or Anthropic Messages APIs with atomic resume checkpoints under `<kb_dir>/build/`:

```bash
# Initial build (optionally pass --llm-reduce-model <model> and --embed for dense vectors)
python3 core/insightpro_cli.py kb build /path/to/my-kb \
  --input /path/to/papers_or_archives \
  --domain recsys --name "Recommender Systems" \
  --llm-provider openai-responses --llm-model gpt-4o-mini \
  --llm-workers 16

# Incrementally add new papers (preserves existing entry IDs & cached clusters)
python3 core/insightpro_cli.py kb build /path/to/my-kb \
  --input /path/to/new_papers --add

# Deterministic offline mode (no LLM API calls, zero cost)
python3 core/insightpro_cli.py kb build /path/to/my-kb \
  --input /path/to/papers --domain recsys --mode heuristic
```

### Option B — Host-Agent Batch Mode (`kb prepare-batch` / `kb ingest-batch`, No Extra API Key)

Let the CLI handle PDF/TeX parsing, digest packing, pre-clustering, JSON Schema checks, and SQLite/FTS5 compilation while your active coding agent fills compact JSON shards (`build/batches/*.out.json`):

```bash
# 1. Extract & digest papers into Map shards (build/batches/map_*.in.json)
python3 core/insightpro_cli.py kb prepare-batch /path/to/my-kb \
  --input /path/to/papers --domain recsys --name "Recommender Systems" --shard-size 5

# 2. (Your active host agent writes schema-valid map_*.out.json shards), then ingest:
python3 core/insightpro_cli.py kb ingest-batch /path/to/my-kb

# 3. Prepare Reduce cluster shards (build/batches/reduce_*.in.json)
python3 core/insightpro_cli.py kb prepare-batch /path/to/my-kb --stage reduce --shard-size 5

# 4. (Host agent writes reduce_*.out.json), then compile kb.sqlite & kb.json atomically:
python3 core/insightpro_cli.py kb ingest-batch /path/to/my-kb

# 5. Verify integrity (manifest, ENTRY_ID_RE, FTS5, cursors) & check checkpoints anytime:
python3 core/insightpro_cli.py kb inspect /path/to/my-kb --check
python3 core/insightpro_cli.py kb status /path/to/my-kb
```

Pass `--add` to `kb prepare-batch` when appending new papers later to process only delta papers and affected clusters.

### Run Local or Federated Autoresearch & Optional HTTP Server

Pass `--kb <dir>` (or set `INSIGHTPRO_KB_PATH`), and add `--federate` (or set `INSIGHTPRO_KB_FEDERATE=1`) to combine local entries with the public InsightPro API:

```bash
# Hybrid local + remote semantic retrieval
python3 core/insightpro_cli.py --kb /path/to/my-kb --federate semantic "popularity bias" --domain recsys

# Initialize & run grounded autoresearch (use kb-fetch to read local full text)
python3 core/insightpro_cli.py init-task --kb /path/to/my-kb --federate --domain recsys --question "How to mitigate exposure bias in sequential recommendation?"
python3 core/insightpro_cli.py --kb /path/to/my-kb kb-fetch <paper_id|arxiv_id|kb_uri> --task-dir <task_dir> --actor main
python3 core/insightpro_cli.py --kb /path/to/my-kb validate --task-dir <task_dir> --require-web-crosscheck

# Optional: expose a read-only localhost /api/v1/* HTTP server (e.g., for external tools)
python3 core/insightpro_cli.py kb serve /path/to/my-kb --host 127.0.0.1 --port 8765 --federate
```

> Note: Local `kb-fetch` captures verify local paper depth, while `validate --require-web-crosscheck` continues to require live public scholarly evidence (`web-search` / `web-fetch`).

---

## Runtime Tips & Operational Notes

- **Optional PDF extractors (`PyMuPDF`, `pypdf`, or `pdftotext`)**: `web-fetch` and local KB `kb build` / `kb prepare-batch` extract `.pdf` text using `PyMuPDF` (`fitz`) -> `pypdf` -> `pdftotext -layout` (`brew install poppler` on macOS, `apt install poppler-utils` on Debian/Ubuntu). If none is installed, `web-fetch` on a `.pdf` URL records a clean `parse_or_schema_error` retrieval failure (which downgrades `validate` from `verified` to `partial`) and advises reading the HTML or abstract page (`https://arxiv.org/html/<id>` or `/abs/<id>`) instead.
- **Local KB guardrails**: Full local `--kb` / `--federate` limits, archive safety checks, and `kb_origin` lock rules are documented in [Build & Use a Local Knowledge Base (`--kb`)](#build--use-a-local-knowledge-base---kb) and [`local-kb.md`](https://github.com/liuhanzuo/InsightPro-plugins/blob/main/core/skills/insightpro/references/local-kb.md).
- **AGY Orchestrator (`gemini-pro-orchestrator-*`) & long headless runs**: Orchestrator models natively handle `Plan → Execute` handoffs and dispatch multi-round `invoke_subagent` workers without extra configuration. When running full multi-agent ideation headlessly via `agy -p`, pass a generous `--print-timeout` (or `--print-timeout 0` to wait until completion), or continue across turns with `agy --resume <conversation_id>`—all task shards, cards, and reviews under `.insightpro/tasks/<task_id>/` persist cleanly across turns.
- **Codex multi-agent & `gpt-6.2-sol` (`ultra`)**: Native `spawn_agent` / `wait_agent` multi-thread workflows work out of the box with actor-sharded evidence when outbound network access is enabled (`-c sandbox_workspace_write.network_access=true`). For headless `codex exec` multi-agent runs, **omit `--ephemeral`** because subagent thread spawning requires rollout persistence on disk.

---

## Validation Tiers & Guarantees

Running `insightpro_cli.py validate` evaluates three deterministic layers against `.insightpro/tasks/<task_id>/`:

- **Layer 1 (Schema & Invariants)**: Validates Draft 2020-12 JSON Schemas (`core/schemas/*.schema.json`), `>= 3` distinct `previous_work` entries, `novelty_check` fields, and chronological `retain`/`revise`/`withdraw`/`selection` review invariants.
- **Layer 2 (Evidence Integrity)**: Checks same-origin API responses and public HTTPS source policy (matching upstream `InsightPro/tools/web_search.py` without custom local DNS/IP/redirect blocking, so VPN/TUN and corporate proxies work out of the box), recomputes SHA-256 digests on every referenced immutable snapshot, verifies cited InsightPro entry IDs (`-P...` / `-I...`) against verified task evidence, and classifies external `previous_work` as `captured`, `cited_only`, or `unverifiable`.
- **Layer 3 (Status Synthesis)**:
  - `verified`: 0 errors, `logging_enabled=true`, verified InsightPro problem + insight IDs, all prior works backed by captured snapshots, captured public web evidence + `novelty_check` web fields present, 0 retrieval failures, no waived requirements.
  - `partial`: Structurally valid, but some works are `cited_only`, web cross-checks were skipped/unlogged, `--allow-missing-entry-ids` was waived, or upstream retrieval errors occurred.
  - `unverified`: Validation failed, `--no-log` was set, `clean-task --evidence-only` cleared evidence, or no task ledger exists.

**Important scope disclaimer**: Passing `validate` checks structural schema and immutable evidence bindings only—it does not establish scientific novelty or experimental correctness. Every validated result is bound to a specific `(idea_id, version, content_sha256, evidence_generation, policy)`.

---

## Repository Layout & Development

```text
core/
  VERSION                          # Canonical Core & adapter version (0.9.0)
  metadata.json                    # Single source of truth for discovery metadata
  schemas/                         # Draft 2020-12 JSON Schemas (incl. kb_manifest, kb_paper_card, kb_synthesis_cluster)
  insightpro_core/                 # Python 3.9+ stdlib Core (backend, kb/*, client, web, ledger, store, schema, validator, cli, hooks)
  insightpro_cli.py                # CLI entrypoint
  skills/insightpro/               # Shared Soft Core SKILL.md, references/ (incl. local-kb.md), and adapters/*.md
plugins/
  agy/insightpro/                  # AGY adapter (plugin.json, hooks/, rules/) + synced Core skill
  codex/insightpro/                # Codex adapter (.codex-plugin/plugin.json) + synced Core skill
  claude-code/insightpro/          # Claude Code adapter (.claude-plugin/plugin.json, hooks/) + synced Core skill
  cursor/insightpro/               # Cursor adapter (.cursor-plugin/plugin.json, rules/, hooks/) + synced Core skill
  opencode/insightpro/             # OpenCode v2 zero-dep ESM plugin (`opencode-plugin-insightpro`, execute.after hook) + synced Core skill
  dsh/insightpro/                  # DeepSeek Harness zero-dep Cordis ESM SkillProvider (`dsh-plugin-insightpro`) + synced Core skill
  kimi-code/insightpro/            # Kimi Code CLI adapter (kimi.plugin.json, hooks/) + synced Core skill
  zcode/insightpro/                # ZCode adapter (.zcode-plugin/plugin.json, hooks/hooks.json, EN/ZH README) + synced Core skill
  qoder/insightpro/                # Qoder adapter (.qoder-plugin/plugin.json, hooks/) + synced Core skill
  pi/insightpro/                   # Pi package (`pi-plugin-insightpro`, pure ESM tool_result hook) + synced Core skill
  infinity/insightpro/             # Infinity Code adapter (zero-dep stdio MCP server, INFINITY.md, plugin.json) + synced Core skill
package.json                       # Root Pi package manifest (`private: true`) for direct git installs
scripts/
  build.py                         # Syncs core/ into plugins/ in-place & updates all marketplaces (--check, --pin-dsh-commit)
  collect_stats.py                 # Aggregates GitHub traffic, releases, npm & optional API usage into stats-branch SVGs/badges
  marketplace_config.json          # Git ref & pinned DSH bundle commit/timestamp for marketplace indexes
.github/
  workflows/update-stats.yml       # Daily GitHub Actions job publishing charts, badges & ledger to orphan `stats` branch
.agents/
  plugins.json                     # AGY workspace plugin discovery pointing at plugins/agy
  plugins/marketplace.json         # Codex marketplace catalog
.antigravity-plugin/
  marketplace.json                 # AGY marketplace catalog referencing SHA-256 pinned zip archive
  dist/insightpro.zip              # Deterministic AGY release zip archive
.claude-plugin/marketplace.json    # Claude Code marketplace catalog
.cursor-plugin/marketplace.json    # Cursor marketplace catalog (strict schema)
.dsh/plugin-market-index.json      # DSH Format 1 plugin market index
.kimi-code/marketplace.json        # Kimi Code custom marketplace v2 catalog
.qoder-plugin/marketplace.json     # Qoder marketplace catalog (prioritized ahead of .claude-plugin/)
.zcode-plugin/marketplace.json     # ZCode marketplace catalog (with en/zh-CN description_i18n)
docs/
  ARCHITECTURE.md                  # Internal architecture & state invariants
  COMPATIBILITY.md                 # Per-harness test matrix, versions, and honest boundaries
  E2E_TEST_REPORT.md               # Live single/multi-agent, AGY Orchestrator, and Codex Ultra E2E report
tests/
  unit/                            # Fast isolated Core unit & contract tests
  integration/                     # Hooks, build consistency, and 11-harness CLI / MCP / marketplace tests
```

Sync plugins and test locally:

```bash
python3 scripts/build.py
python3 scripts/build.py --check
python3 -m unittest discover -s tests -v
# Optional live API / public web E2E & remote marketplace validation:
INSIGHTPRO_LIVE=1 INSIGHTPRO_VERIFY_REMOTE_MARKETPLACE=1 python3 -m unittest discover -s tests -v
```

See [ARCHITECTURE.md](https://github.com/liuhanzuo/InsightPro-plugins/blob/main/docs/ARCHITECTURE.md), [COMPATIBILITY.md](https://github.com/liuhanzuo/InsightPro-plugins/blob/main/docs/COMPATIBILITY.md), and [E2E_TEST_REPORT.md](https://github.com/liuhanzuo/InsightPro-plugins/blob/main/docs/E2E_TEST_REPORT.md) for full details. License: [MIT](LICENSE).
