# InsightPro Cross-Harness E2E Test Report (`v0.3.0`)

This report documents automated verification, marketplace/package validation, and live end-to-end (E2E) research runs on `main` (`v0.3.0`, post-fix baseline `5dc0b38` / `638dd29` / `b8a3e1e`) across all supported agent harnesses, including native orchestrator and ultra-reasoning workflows.

> **Disclaimer**: Deterministic `insightpro_cli.py validate` certifies structural schema compliance, SHA-256 immutable evidence capture, and version-bound review invariants. It does **not** certify scientific novelty or experimental correctness.

---

## 1. Test Environment & Host Matrix

- **Host OS / Architecture**: macOS (`darwin-arm64`)
- **Runtime**: Python 3.9+ standard library only (`core/`, zero third-party Python or Node dependencies)
- **Live Knowledge & Literature Endpoints**:
  - Public read-only InsightPro API (`https://insightpro-api.einsia.ai`, no API key required)
  - Public scholarly indexes (`arXiv`, `OpenAlex`, `Crossref`, `DataCite`, `Semantic Scholar`)
- **PDF Tooling State on Test Host**: `pdftotext` (`poppler`) was intentionally **not** installed on the test host, exercising graceful PDF retrieval degradation and error reporting during live runs.
- **Tested Harness CLIs & Models**:
  - **Antigravity (`agy`)**: `1.5.23` — `gemini-4-neon-xhigh` (standard single/multi), `gemini-pro-orchestrator-neon` (Orchestrator `Plan` `gemini-4-neon-xhigh` → `Execute` `gemini-4-hydrogen-xhigh`)
  - **OpenAI Codex (`codex`)**: `codex-cli 0.172.0` — `gpt-6.2-sol` (`model_reasoning_effort="xhigh"` and `"ultra"`)
  - **DeepSeek Harness (`dsh`)**: `0.2.2-rc.5` — official DeepSeek `deepseek-flash` (`max`)
  - **Claude Code (`claude-code`)**: `2.1.335` — official plugin/marketplace validation + `PostToolUse` hook tests (live Anthropic server inference has not yet been run locally; see Section 6)

---

## 2. Automated Tests, Packaging & Marketplace Validation

| Check Suite | Scope | Result | Notes |
|---|---|---|---|
| `python3 scripts/build.py --check` | Byte-for-byte sync of `core/` → 4 `plugins/` bundles & 4 marketplaces | **Passed** | Zero drift across `agy`, `codex`, `claude-code`, `dsh` |
| `python3 -m unittest discover -s tests -v` | Core invariants, L1/L2/L3 validator, hooks, packaging, 4-CLI marketplace contracts | **Passed (`48/48`)** | `0` failures (`2` optional live/remote env skips on offline run; `56/56` on the local non-packaged bridge test suite) |
| `agy plugin validate` (`./plugins/agy/insightpro`, `.antigravity-plugin/dist/insightpro.zip`, `.antigravity-plugin/marketplace.json`) | AGY plugin manifest, ZIP archive SHA-256, remote marketplace check (`--strict --json`) | **Passed** | `0` errors, `0` warnings |
| `codex plugin marketplace add` / `plugin add` / `plugin list --json` / `plugin remove` | Isolated `CODEX_HOME` catalog discovery & lifecycle | **Passed** | Zero errors |
| `claude plugin validate ./plugins/claude-code/insightpro` & `.` | Claude Code plugin manifest, hooks, marketplace catalog | **Passed** | Zero errors |
| `dsh plugin --profile <name> add` / `--dump-config` + Node ESM Cordis & Market Index checks | Cordis `SkillProvider` (`apply`/`list`/`get`) + `@deepseek-ai/dsh-plugin-market-index` (`parseMarketIndex` / `marketInstallTarget`) | **Passed** | Format 1 market index pinned to `main` commit SHA |

---

## 3. Baseline Live Single-Agent & Native Multi-Agent Matrix (6/6 `verified`)

All baseline E2E runs targeted the live domain **`adaptive-compute-termination`** (research question: training-free uncertainty signals for adaptive compute termination):

- **Single-Agent (`--mode strict_single`)**: Single-session workflow (`init-task` → InsightPro API + public web cross-checks → `save-idea` → `validate` → `export`).
- **Native Multi-Agent (`--mode native_research`)**: Coordinator creates self-contained child prompts with `worker-brief` (`--access shared-write` / `--access return-only`), delegates across native host subagents/threads writing to isolated `evidence/shards/<actor>.jsonl`, and completes the full review lifecycle (`v001.json` → `critique` → `revision_response` → `v002.json` → `selection` → `validate` → `export`).

| Harness & Mode | CLI / Model | Elapsed | Native Delegation & `worker-brief` | Shards / Records (API / Entries / Papers / URLs / Web Searches) | Review Lifecycle | Outputs (`IDEA.md` / `IDEAS.json` / `SEARCH_LOG.md` / `SUMMARY.md`) | Validation Status |
|---|---|---:|---|---|---|---|---|
| **Codex Single** | `codex 0.172.0` (`gpt-6.2-sol` `xhigh`) | `280.4s` | N/A (`strict_single`) | `1` (`main`) / `8` recs (`4` / `10` / `8` / `4` / `4`) | `v001` | `9.2 KB` / `13.2 KB` / `3.4 KB` / `0.6 KB` | **`verified`** (`0` err, `0` warn, `0` failures) |
| **DSH Single** | `dsh 0.2.2-rc.5` (`deepseek-flash` `max`) | `301.3s` | N/A (`strict_single`) | `1` (`main`) / `9` recs (`4` / `10` / `6` / `5` / `5`) | `v001 → v002` | `19.7 KB` / `28.4 KB` / `4.7 KB` / `0.6 KB` | **`verified`** (`0` err, `0` warn, `0` failures) |
| **AGY Single** | `agy 1.5.23` (`gemini-4-neon-xhigh`) | `743.9s` | N/A (`strict_single`) | `1` (`main`) / `11` recs (`7` / `27` / `7` / `4` / `4`) | `v001` | `17.8 KB` / `25.7 KB` / `5.6 KB` / `0.7 KB` | **`verified`** (`0` err, `0` warn, `0` failures) |
| **Codex Multi** | `codex 0.172.0` (`gpt-6.2-sol` `xhigh`) | `779.7s` | `spawn_agent`, `worker-brief` ×3 | `4` (`explorer-ip`, `checker-web`, `critic-1`, `main`) / `45` recs (`4` / `20` / `7` / `39` / `41`) | `v001 → critique(revise) → revision_response → v002 → selection` | `12.3 KB` / `26.8 KB` / `17.4 KB` / `0.9 KB` | **`verified`** (`0` err, `0` warn, `0` failures) |
| **DSH Multi** | `dsh 0.2.2-rc.5` (`deepseek-flash` `max`) | `1314.4s` | `subagent` ×2, `subagent_fork` ×1, `wait_agent` ×3, `worker-brief` ×4 | `3` (`explorer-ip`, `checker-web`, `main`) / `77` recs (`53` / `85` / `18` / `22` / `24`) | `v001 → critique(revise) → revision_response → v002 → selection` | `29.7 KB` / `39.3 KB` / `19.6 KB` / `0.9 KB` | **`verified`** (`0` err, `0` warn, `0` failures) |
| **AGY Multi** (post-`5dc0b38`) | `agy 1.5.23` (`gemini-4-neon-xhigh`) | `1387.2s` | `invoke_subagent` ×3, `worker-brief` ×4 | `3` (`explorer-ip`, `checker-web`, `main`) / `24` recs (`17` / `66` / `13` / `1` / `6`) | `v001 → critique(revise) → revision_response → v002 → selection` | `23.7 KB` / `30.4 KB` / `7.6 KB` / `1.0 KB` | **`verified`** (`0` err, `0` warn, `0` failures) |

---

## 4. Native Orchestrator & Ultra Multi-Agent Verification

Both high-capability native orchestrator/ultra modes were tested live on `adaptive-compute-termination` against the hardened `5dc0b38` Core.

### 4.1 Codex `gpt-6.2-sol` (`model_reasoning_effort="ultra"`)

- **Execution**: Single uninterrupted headless run (`returncode = 0`, `562.6s`) with `-c sandbox_workspace_write.network_access=true` and rollout persistence enabled (`--ephemeral` omitted).
- **Native Multi-Agent Topology**:
  - `worker-brief` ×5 generated self-contained child prompts.
  - Native `spawn_agent` / `wait_agent` spawned **5 concurrent Codex threads** (verified via 5 distinct rollout files in session logs), producing **5 actor shards**: `library`, `frontier`, `critic`, `selector`, and `main`.
- **Evidence & Outputs**:
  - `89` total ledger records (`18` API calls, `66` entries, `28` papers, `31` URLs, `69` web searches; `0` API failures, `1` web failure).
  - Complete lifecycle: `v001` → `critique(revise, actor=critic)` → `revision_response(actor=main)` → `v002` → `selection(actor=selector)` → `validate` → `export`.
  - Non-empty exports: `IDEA.md` (`14.8 KB`), `IDEAS.json` (`26.0 KB`), `SEARCH_LOG.md` (`22.2 KB`), `SUMMARY.md` (`0.9 KB`).
- **Live L2 Self-Correction & Status**:
  - The hardened L2 validator flagged `6` `EVIDENCE_WORK_MISMATCH` read-depth overclaims in `v001`; the coordinator resolved all of them cleanly in `v002` (`ok = True`, `errors = []`).
  - Final status was **`partial`** (not `verified`) solely because 1 optional PDF lookup (`https://aclanthology.org/2026.emnlp-main.581.pdf`) cleanly logged `parse_or_schema_error` due to missing `pdftotext` on the host.

### 4.2 AGY Orchestrator (`gemini-pro-orchestrator-neon`)

- **Native Orchestration Mechanics**: Worked out of the box with no custom agent profiles—automatically running the two-phase `Plan` (`gemini-4-neon-xhigh`) → `exit_plan_mode` → `Execute` (`gemini-4-hydrogen-xhigh`) handoff and dispatching **6 `invoke_subagent` workers** across exploration, audit, critique, revision, and selection.
- **Cross-Turn State Persistence & Resume**:
  - **Initial turn (`2075.4s`)**: Dispatched `explorer-library` (`36` records), `explorer-frontier` (`38` records), and `novelty-auditor` (`41` records), capturing `115` evidence records (`36` API calls, `163` entries, `59` papers, `33` URLs, `78` web searches) before reaching `--print-timeout`.
  - **Resume 1 (`agy --resume`)**: Continued seamlessly from `.insightpro/tasks/<task_id>/` without repeating exploration; dispatched `critic-peer`, `reviser-author`, and `selector-panel` (`invoke_subagent` ×3). Hardened L2 checks caught `6` `EVIDENCE_WORK_MISMATCH` read-depth overclaims in `v001`, which `reviser-author` resolved in `v002` (`0` errors). At the end of Resume 1, the `selector-panel` subagent encountered one malformed `send_message` call (missing `Recipient`).
  - **Resume 2 (`agy --resume`)**: Completed cleanly (`returncode = 0`) with `selection(actor=main)` → `validate` → `export`.
- **Outputs & Status**:
  - Complete lifecycle: `v001` → `critique(revise, actor=critic-peer)` → `revision_response(actor=reviser-author)` → `v002` → `selection(actor=main)` → `validate` → `export`.
  - Non-empty exports: `IDEA.md` (`36.2 KB`), `IDEAS.json` (`47.5 KB`), `SEARCH_LOG.md` (`27.9 KB`), `SUMMARY.md` (`1.0 KB`).
  - Final status was **`partial`** (`ok = True`, `errors = []`) solely because 1 optional PDF lookup (`https://arxiv.org/pdf/2611.00166`) cleanly logged `parse_or_schema_error` due to missing `pdftotext` on the host.

---

## 5. Defects Caught During E2E & Structural Hardening (`5dc0b38`)

Live E2E testing and a follow-up single-round independent audit exposed two pre-fix L2 defects plus 10 edge cases, all resolved structurally in `5dc0b38` (and re-verified via unit tests and live `AGY Multi`, `Codex Ultra`, and `AGY Orchestrator` runs):

1. **Snapshot Indexing for `web-search` & `arxiv-search` (`payload['papers']`)**: Pre-fix `AGY Multi` failed (`5` `EVIDENCE_WORK_MISMATCH` errors) because L2 ledger indexing read `payload['results']` / `payload['works']` but skipped `payload['papers']` returned by `arxiv-search` and `web-search`. Unified row identity extraction fixed this (`0` mismatch errors in post-fix `AGY Multi`).
2. **Canonical Scholarly Identity & Alias Deduplication**: Unified URL normalization, bare/prefixed DOI matching (including `#` / `%23`), arXiv ID parsing (handling versioned vs. versionless links, legacy `.subject-class` paths, and `%61bs` URL encoding), and Union-Find alias merging (`alias_parent`) so equivalent references and `DUPLICATE_PREVIOUS_WORK` checks resolve consistently.
3. **Positive `read_depth` Truthfulness Classifier**: `validator.py` now enforces positive backing for claimed `read_depth`—rejecting `full_text*` claims backed only by `truncated=True` fetches, `/abs/` abstract pages, metadata-only Crossref rows, or `source_card_available=False` API paper stubs (actively caught and self-corrected live in both `Codex Ultra` and `AGY Orchestrator`).
4. **CLI JSON `--content-file` Registration & Citations**: `register-evidence --content-file` now parses JSON objects directly instead of wrapping them as raw text, and citing lookups reuse canonical arXiv/DOI identifiers.

---

## 6. Claude Code Coverage & Release Boundaries

- **Claude Code (`2.1.335`)**:
  - Official CLI validation (`claude plugin validate ./plugins/claude-code/insightpro`, `claude plugin validate .`), `PostToolUse` hook tests, and marketplace catalog verification all passed on `main`.
  - Headless single-agent and native multi-agent (`Agent` + `isolation: worktree`) workflows were exercised through a non-packaged local test bridge kept strictly in a local-only test branch (never included in `main`).
  - **Honest Caveat**: Live Anthropic Claude inference against official Anthropic servers has **not** yet been run locally.

---

## 7. Operational Tips (Summarized from `README.md`)

- **PDF Extraction**: Install `poppler` (`brew install poppler` on macOS / `apt install poppler-utils` on Linux) if workflows frequently fetch direct `.pdf` URLs; otherwise `web-fetch` safely logs a retrieval failure and guides agents toward HTML/abstract URLs (`/html/<id>` or `/abs/<id>`).
- **AGY Orchestrator**: Deep multi-round subagent runs can exceed short CLI print timeouts; use a generous `--print-timeout` (or `0`) for `agy -p`, or resume seamlessly with `agy --resume <conversation_id>`.
- **Codex Multi-Agent / Ultra**: Keep outbound HTTPS enabled (`-c sandbox_workspace_write.network_access=true`) and **omit `--ephemeral`** in headless `codex exec` runs so native `spawn_agent` threads can load persisted rollouts.

---

## 8. Qoder (`v0.5.0`) Validation & Local Codex Bridge Boundary

Added in `v0.5.0` (`dev0.5.0`) and verified locally on macOS (`darwin-arm64`) against official **`qodercli 1.2.0`**:

- **Strict Plugin Validation (`qodercli plugins validate --strict --json ./plugins/qoder/insightpro`)**: Passed (`ok: true`, `valid: true`, `manifestPath: ".qoder-plugin/plugin.json"`, `version: "0.5.0"`, `errorCount: 0`, `warningCount: 0`, discovered `skills: ["insightpro"]` and `hooks: [PostToolUse Write|Edit command]`).
- **Isolated Marketplace Precedence & Lifecycle (`--config-dir` / `QODER_CONFIG_DIR`)**: Passed `plugins marketplace add`, `plugins install insightpro@insightpro --json`, `plugins list --json` (confirmed `installPath/.qoder-plugin/plugin.json` exists, proving `.qoder-plugin/marketplace.json` takes precedence ahead of `.claude-plugin/marketplace.json`), `skills list --all` (`insightpro:insightpro`), `plugins uninstall`, and `plugins marketplace remove`.
- **Hook Wrapper (`plugins/qoder/insightpro/hooks/validate_artifact.py` + `hooks/hooks.json`)**: Verified via both direct Python wrapper calls and literal `hooks.json` `PostToolUse` command execution (`${QODER_PLUGIN_ROOT}`) across unrelated-file fast ignore, unrelated `reviews/` directories, invalid/valid Idea Cards (including `filePath`, `file_path`, `v0001.json`, and non-dict JSON `[]`), invalid/valid Research Blueprints, symlinked artifact directory rejection, and corrupt JSON overwriting stale `hook-latest.json`. (Qoder IDE `edit_file` / `feedback` hooks were not locally exercised.)
- **Honest Headless `-p` / Local Codex Bridge Boundary**: Attempting `qodercli -p "..."` or `qodercli --list-models` on an unauthenticated host fails with `Not logged in · Please run /login` (`qodercli status --output json` reports `{"logged_in": false, "version": "1.2.0", "allow_byok": 0}`), and Qoder CLI does not consume unauthenticated `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` overrides (BYOK custom models require an authenticated Qoder account with `allow_byok`). Live `-p` E2E execution via `sim_codex_bridge.py` therefore remains pending Qoder CLI authentication + BYOK enablement on the test host.
