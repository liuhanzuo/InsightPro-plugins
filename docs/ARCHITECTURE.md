# InsightPro Plugin Architecture

**Harness-agnostic Core · Harness-native Execution**

InsightPro separates scientific capabilities, evidence integrity, and deterministic validation
(**Core**) from each host CLI's discovery, hooks, and execution conventions (**Adapters**). Rather
than embedding another agent runtime or spawning nested CLI processes, the plugin executes strictly
inside the user's active session.

## 1. Repository Layout

```text
core/
  VERSION                          # Canonical Core & Adapter version
  metadata.json                    # Single source of truth for discovery metadata
  schemas/                         # Draft 2020-12 JSON Schemas (incl. blueprint + kb_* schemas)
  insightpro_core/                 # Python 3.9+ stdlib library (Single Source of Truth)
    schema.py                      # Draft 2020-12 subset validator anchored on schemas/
    utils.py                       # Portable locking (fcntl/msvcrt), symlink-safe boundaries, secret redaction
    knowledge/client.py            # Read-only InsightPro v1 HTTP client + same-origin redirect enforcement
    knowledge/backend.py           # Unified KnowledgeBackend: remote API, LocalKBBackend, FederatedKBBackend
    knowledge/web.py               # Public arXiv / OpenAlex / Crossref / DataCite / Semantic Scholar
    kb/                            # Local KB ingestion (TeX AST, PDF fallback), $0-resume Map-Reduce, SQLite FTS5/RRF store, localhost server
    evidence/ledger.py             # Actor-sharded JSONL logs, generation gating, kb:// & remote snapshots
    artifacts/store.py             # Task store (.insightpro/tasks/<id>/), immutable ideas/blueprints/reviews, worker briefs
    validation/validator.py        # 3-layer validation, version-bound certification & chronological review commit
    hooks.py                       # Shared PostToolUse hook evaluator with task ownership verification
    cli.py                         # Unified CLI exposing knowledge, kb/*, kb-fetch, web, task, evidence, worker-brief, validate, export
    __main__.py                    # Enables `python3 -m insightpro_core`
  insightpro_cli.py                # Executable CLI entrypoint
  skills/insightpro/               # Soft Core SKILL.md, references/ (incl. local-kb.md), and adapters/*.md
plugins/                           # Ready-to-install harness bundles (host adapters live here; skills/ synced from core/)
  agy/insightpro/                  # Antigravity root manifest, PostToolUse hook, AGENTS.md rules
  codex/insightpro/                # Codex .codex-plugin manifest
  claude-code/insightpro/          # Claude Code .claude-plugin manifest & PostToolUse hook
  dsh/insightpro/                  # DeepSeek Harness zero-dep ESM Cordis bundle (`dsh-plugin-insightpro`)
  qoder/insightpro/                # Qoder adapter (.qoder-plugin/plugin.json, hooks/) + synced Core skill
scripts/
  build.py                         # Syncs core/ -> plugins/, computes source_tree_sha256, syncs all 5 marketplaces
  marketplace_config.json          # Branch/ref + pinned DSH bundle commit/timestamp (kept outside core/ hash)
.agents/plugins.json               # AGY workspace discovery (plugins/agy)
.agents/plugins/marketplace.json   # Codex marketplace catalog
.antigravity-plugin/               # AGY marketplace catalog (marketplace.json) + deterministic archive (dist/insightpro.zip)
.claude-plugin/marketplace.json    # Claude Code marketplace catalog
.dsh/plugin-market-index.json      # DSH Format 1 plugin market index
.qoder-plugin/marketplace.json     # Qoder marketplace catalog (prioritized ahead of .claude-plugin/)
tests/                             # Organized into unit/ and integration/
```

## 2. Task-Scoped State & Multi-Agent Concurrency

State is keyed by `task_id` (`task_format: "insightpro.task.v1"`) under `.insightpro/tasks/<task_id>/`,
decoupled from host CLI session IDs:

```text
.insightpro/tasks/<task_id>/
  .generation.lock                 # Exclusive generation gate preventing stale workers after cleanup
  task.json                        # Question, scope, requested_mode, host_enforcement, evidence_generation
  evidence/
    shards/<actor>.jsonl           # Append-only per-actor shard (must match row.actor == <actor>)
    ledger.jsonl                   # Rebuilt deterministically from authoritative shards/*.jsonl
    responses/<sha256>.json        # Content-addressed immutable snapshots (structured secrets redacted before hash)
    reading_cache/
      text/<text_sha256>.txt       # Immutable extracted text objects
      urls/<url_sha256>.json       # Atomic URL manifests binding URLs to text digests
  ideas/<idea_id>/
    v001.json, ..., latest.json    # Immutable monotonic versions stamped with content_sha256
  blueprints/<blueprint_id>/
    v001.json, ..., latest.json    # Frozen source_idea_id@vNNN & source_content_sha256 bound Research Blueprints
  reviews/<review_id>.json         # Immutable chronological events (seq=1,2,...) referencing target_version
  validation/
    ideas/<idea_id>@vNNN.json      # Version-bound certification receipts (version + digest + generation + policy)
    blueprints/<bp_id>@vNNN.json   # Version-bound blueprint certification receipts
    latest.json, latest-task.json, hook-latest.json
  outputs/                         # Exported IDEAS.json, IDEA.md, SEARCH_LOG.md, SUMMARY.md & blueprints/<id>/
```

- **Shared write & return-only handoffs**: `worker-brief` generates self-contained assignments carrying
  scope, domains, absolute paths, and `--actor <worker_id>`. Workers with shared write access execute CLI
  calls into isolated actor shards; read-only or isolated-worktree workers use `--access return-only` and
  return structured findings/drafts through host messaging for the parent coordinator to persist cleanly.
- **Chronological & version-bound integrity**: `save-review` validates before persisting and converts
  accepted `revise` decisions into new validated `v(N+1)` card versions rather than overlaying mutable text
  onto `v1`. Exports publish exact certified versions matching live `evidence_generation`.

## 3. Three-Layer Validation & Degraded Modes

1. **Layer 1 (Schema & Invariants)**: Validates inputs at the schema boundary (`schema.py` against
   `core/schemas/*.schema.json`), checks `>= 3` distinct `previous_work` entries, `novelty_check` fields,
   9-section Research Blueprint completeness (`blueprint.schema.json`), chronological `retain`/`revise`/`withdraw`/`selection`
   invariants, and peer critique / decision ownership (`CRITIQUE_TARGET_MISMATCH`, `SELF_CRITIQUE`, `DECISION_ACTOR_MISMATCH`).
2. **Layer 2 (Evidence Integrity)**: Rejects symlinks/escapes (including Blueprint `sources[].path`), enforces
   actor-to-shard matching, verifies every ledger row's `sha256` against its immutable snapshot, verifies
   origin binding (`https://...` or `kb://<kb_uid>` in `task.json`), isolates local `kb://` papers from public `web_evidence_records`, verifies
   cited entry IDs against verified snapshots (and hashed `full_context` receipts if present), checks
   canonical identity agreement and Union-Find alias deduplication across normalized URLs/DOIs/arXiv
   IDs/`paper_id`/`evidence_id` (plus `paper_id <-> title` and DOI consistency checks), enforces `read_depth` truthfulness
   against snapshot capabilities (including `kb-fetch` `source_text_sha256` / `returned_text_sha256` digests) and fetched work thresholds (`--min-fetched-works`), enforces
   independent `selection` actors (`SELECTOR_NOT_INDEPENDENT`), verifies Blueprint source-card digest/withdrawn
   invariants (`SOURCE_CARD_HASH_MISMATCH`, `SOURCE_CARD_WITHDRAWN`), and checks captured web cross-check receipts.
3. **Layer 3 (Status Synthesis)**:
   - `verified`: 0 errors, `logging_enabled=true`, verified InsightPro problem + insight IDs, all prior
     works backed by captured snapshots/cards, captured web evidence + `novelty_check` web fields present,
     0 retrieval failures, and no waived checks.
   - `partial`: 0 errors, but missing captured web cross-checks, `cited_only` works, `--allow-missing-entry-ids`
     waiver, or upstream API/web failures occurred.
   - `unverified`: validation failed, `--no-log` set, evidence cleared (`clean-task --evidence-only`), or
     no task ledger exists.

Every report carries `scope_disclaimer`: passing `validate` checks deterministic schema and evidence
integrity only and never establishes scientific novelty or correctness.
