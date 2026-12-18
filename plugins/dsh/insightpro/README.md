# InsightPro Native Plugins

**Harness-agnostic Core · Harness-native Execution** (`v0.6.0`)

`InsightPro-plugins` provides one shared scientific **Core** (Python 3.9+ standard library only, zero third-party dependencies, no nested agent orchestrators) packaged with thin host-native **Adapters** for:

- **Antigravity (`agy`)** — `plugins/agy/insightpro`
- **OpenAI Codex (`codex`)** — `plugins/codex/insightpro`
- **Claude Code (`claude-code`)** — `plugins/claude-code/insightpro`
- **DeepSeek Harness (`dsh`)** — `plugins/dsh/insightpro`
- **Qoder (`qoder`)** — `plugins/qoder/insightpro`

It connects your active coding/research session to the public read-only [InsightPro](https://lab.einsia.ai/insightpro) research library (`https://insightpro-api.einsia.ai`, no API key required) plus public scholarly indexes (arXiv, OpenAlex, Crossref, DataCite, Semantic Scholar), while maintaining an immutable actor-sharded evidence ledger and 3-layer validation.

---

## Install & Quickstart

Repository: `https://github.com/liuhanzuo/InsightPro-plugins` (default branch `main`, `v0.6.0`).

### Antigravity (`agy`)

**Workspace discovery (`.agents/plugins.json`)**: Cloning or opening this repository in Antigravity automatically discovers `plugins/agy/insightpro` via `.agents/plugins.json`. Install locally, or validate the local plugin, its release archive, or the GitHub subfolder directly:

```bash
agy plugin install ./plugins/agy/insightpro
agy plugin validate ./plugins/agy/insightpro --strict --json
agy plugin validate ./.antigravity-plugin/dist/insightpro.zip --strict --json
agy plugin validate https://github.com/liuhanzuo/InsightPro-plugins/tree/main/plugins/agy/insightpro --strict --json
```

**AGY marketplace catalog (`.antigravity-plugin/marketplace.json`)**: Lists `insightpro` (`source.type = "archive"`, pinned by SHA-256 to `.antigravity-plugin/dist/insightpro.zip`), and validates via:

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

---

## Single-Agent vs. Native Multi-Agent Workflows

InsightPro adapts to how you invoke the host harness without taking over your session, model, permissions, or quota:

1. **Direct Lookup**: Domain discovery (`domains`), mechanism/problem inspection (`semantic`, `search`, `entry`), and paper lookup (`paper`, `papers`) answer directly from verified outputs—no Idea Card boilerplate or export is forced.
2. **Single-Session / Strict Single Ideation**: Initialize a workspace with `init-task`, run 3-checkpoint API + public literature cross-checks (`web-search`, `web-citing`, `web-fetch`), save Idea Cards (`save-idea`), run 3-layer deterministic checks (`validate`), and export (`export`).
3. **Harness-Native Multi-Agent**: Use AGY `/swarm` / `/teamwork` / `invoke_subagent` (including AGY Orchestrator `Plan → Execute` models), Codex `spawn_agent` (including `gpt-6.2-sol` / `ultra` multi-thread runs), Claude `Agent` / Agent Teams, DSH `subagent` / `workflow` / Team mode, or Qoder built-in `Agent` (`general-purpose`, `Explore`, `Plan`) / `--worktree`. Coordinators build self-contained child prompts with `worker-brief`:
   - `--access shared-write`: Workers sharing writable storage log directly into isolated `evidence/shards/<actor>.jsonl` shards and locked `ideas/<id>/vNNN.json` versions.
   - `--access return-only`: Read-only or isolated-worktree workers run queries read-only and return structured JSON findings/drafts via native messaging for the parent coordinator to persist with `--actor` attribution and validate.

---

## Runtime Tips & Operational Notes

- **Optional PDF extractors (`PyMuPDF`, `pypdf`, or `pdftotext`)**: `web-fetch` and local KB `kb build` / `kb prepare-batch` extract `.pdf` text using `PyMuPDF` (`fitz`) -> `pypdf` -> `pdftotext -layout` (`brew install poppler` on macOS, `apt install poppler-utils` on Debian/Ubuntu). If none is installed, `web-fetch` on a `.pdf` URL records a clean `parse_or_schema_error` retrieval failure (which downgrades `validate` from `verified` to `partial`) and advises reading the HTML or abstract page (`https://arxiv.org/html/<id>` or `/abs/<id>`) instead.
- **Local Knowledge Bases (`--kb`) & federation (`--federate`)**: Build local InsightPro SQLite knowledge bases directly from downloaded PDFs and LaTeX source archives (`kb build` via stdlib OpenAI/Anthropic HTTP APIs, or provider-free `kb prepare-batch` / `kb ingest-batch` using your active host agent; `--add` for incremental paper additions; `kb serve` for optional localhost `/api/v1/*` HTTP). Pass `--kb <dir>` (and optional `--federate`) to run full local/federated autoresearch, while keeping `validate --require-web-crosscheck` strictly anchored on live public scholarly web verification.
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
  VERSION                          # Canonical Core & adapter version (0.6.0)
  metadata.json                    # Single source of truth for discovery metadata
  schemas/                         # Draft 2020-12 JSON Schemas (incl. kb_manifest, kb_paper_card, kb_synthesis_cluster)
  insightpro_core/                 # Python 3.9+ stdlib Core (backend, kb/*, client, web, ledger, store, schema, validator, cli, hooks)
  insightpro_cli.py                # CLI entrypoint
  skills/insightpro/               # Shared Soft Core SKILL.md, references/ (incl. local-kb.md), and adapters/*.md
plugins/
  agy/insightpro/                  # AGY adapter (plugin.json, hooks/, rules/) + synced Core skill
  codex/insightpro/                # Codex adapter (.codex-plugin/plugin.json) + synced Core skill
  claude-code/insightpro/          # Claude Code adapter (.claude-plugin/plugin.json, hooks/) + synced Core skill
  dsh/insightpro/                  # DeepSeek Harness zero-dep Cordis ESM SkillProvider (`dsh-plugin-insightpro`) + synced Core skill
  qoder/insightpro/                # Qoder adapter (.qoder-plugin/plugin.json, hooks/) + synced Core skill
scripts/
  build.py                         # Syncs core/ into plugins/ in-place & updates all marketplaces (--check, --pin-dsh-commit)
  marketplace_config.json          # Git ref & pinned DSH bundle commit/timestamp for marketplace indexes
.agents/
  plugins.json                     # AGY workspace plugin discovery pointing at plugins/agy
  plugins/marketplace.json         # Codex marketplace catalog
.antigravity-plugin/
  marketplace.json                 # AGY marketplace catalog referencing SHA-256 pinned zip archive
  dist/insightpro.zip              # Deterministic AGY release zip archive
.claude-plugin/marketplace.json    # Claude Code marketplace catalog
.dsh/plugin-market-index.json      # DSH Format 1 plugin market index
.qoder-plugin/marketplace.json     # Qoder marketplace catalog (prioritized ahead of .claude-plugin/)
docs/
  ARCHITECTURE.md                  # Internal architecture & state invariants
  COMPATIBILITY.md                 # Per-harness test matrix, versions, and honest boundaries
  E2E_TEST_REPORT.md               # Live single/multi-agent, AGY Orchestrator, and Codex Ultra E2E report
tests/
  unit/                            # Fast isolated Core unit & contract tests
  integration/                     # Hooks, build consistency, and 5-harness CLI / marketplace tests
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
