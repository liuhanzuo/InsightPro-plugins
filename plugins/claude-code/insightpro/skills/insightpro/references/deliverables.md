# Deliverables, Schemas, and Three-Layer Validation

## 1. Schemas (`scripts/schemas/`)

Schemas live in this skill's `scripts/schemas/` folder, next to `insightpro_cli.py`:
- `scripts/schemas/idea_card.schema.json` — versioned Idea Cards (`ideas/<id>/vNNN.json`)
- `scripts/schemas/review.schema.json` — `critique`, `revision_response`, and `selection` reviews
- `scripts/schemas/blueprint.schema.json` — versioned 9-section Research Blueprints (`blueprints/<id>/vNNN.json`)
- `scripts/schemas/evidence_record.schema.json`, `task.schema.json`, `validation_report.schema.json`

### Idea Card Required Fields (`idea_card.schema.json`)

Every saved Idea Card requires all 8 core fields (non-empty) plus optional Core provenance metadata:
- `title`: concise, specific research title.
- `problem`: target obstacle, why it matters, and at least one verified InsightPro **problem** entry ID
  retrieved during the current task (`<domain>-P<nnnn>`), plus web status check.
- `mechanism`: concrete approach with necessary equations/operations, citing at least one verified
  InsightPro **insight** entry ID (`<domain>-I<nnnn>`) and source domain(s).
- `previous_work`: list of **>= 3 distinct works**, each containing:
  `title`, `url`, `read_depth`, `source_location`, `overlap`, `difference` (plus optional `paper_id`,
  `evidence_id`). If `paper_id` is given, `title` and `arxiv` must agree with the captured InsightPro API
  record (`INCONSISTENT_WORK_IDENTITY` otherwise). Never claim `full_text` if only an abstract,
  InsightPro structured card, or truncated `web-fetch` slice was read—use `excerpt`, `partial_text`,
  `abstract`, `metadata`, or `structured_card` instead.
- `novelty_check`: object with `search_queries`, `closest_work`, `already_done_test`,
  `remaining_contribution`, `unresolved_risks`, plus required web cross-check fields `final_search`,
  `closest_outside_library`, and `library_web_crosscheck` (enforced as errors by `--require-web-crosscheck`).
- `experiment`: concrete falsifiable validation sketch (marking undecided parameters honestly).
- `failure_conditions`: observations or theoretical counterexamples that would overturn the hypothesis.
- `scientific_potential`: honest conditional verdict, strongest grounds, weakest links, and key conditions.

### Research Blueprint Required Fields (`blueprint.schema.json`)

- `title`, `source_idea_id`, `source_version` (`source_content_sha256` bound by `save-blueprint`),
- `sections`: exactly 9 items numbered `1..9`, each >= 80 non-whitespace characters,
- `sources`: non-empty list citing task `evidence_id` and/or task-relative `path` (plus `reading_depth`,
  `used_for`—never overclaim `full_text` on search snapshots, API cards, or truncated fetches),
- `writer_additions` (`string[]`), `unresolved` (`string[]`), `core_mechanism_status` (`preserved` /
  `uncertain` / `needs_revision`).

## 2. Three-Layer Validation Tiers

Run:
```bash
insightpro_cli.py --task-dir <dir> save-idea --file <card.json> --require-web-crosscheck [--min-fetched-works 3]
insightpro_cli.py --task-dir <dir> save-review --file <review.json> [--strict-collaboration]
insightpro_cli.py --task-dir <dir> save-blueprint --file <bp.json> --source-idea-id <id> --source-version <N>
insightpro_cli.py --task-dir <dir> validate [--idea-id <id> | --blueprint-id <bp_id> | --review-id <rev_id> | --file <path> [--kind auto|idea|blueprint]] [--require-web-crosscheck] [--min-fetched-works 3] [--strict-collaboration]
```

- **Layer 1 (Structure & Review Ownership)**: Validates Draft 2020-12 schemas, >=3 non-duplicate
  `previous_work` works, `novelty_check` keys, 9 non-empty Blueprint sections, secret redaction, review
  invariants (`retain`/`withdraw` immutability, unique active selection ranks), and `critique`/`revision_response`
  actor ownership (`CRITIQUE_TARGET_MISMATCH`; hard error for `SELF_CRITIQUE` / `DECISION_ACTOR_MISMATCH`
  / `SELF_RESPONSE` in `native_multi` or `--strict-collaboration`). Passing `--strict-collaboration` on
  `save-review` or `validate` (`--review-id` / task-wide) enforces full peer critiques, point-by-point
  critic `responses[]`, own-card decisions, and independent selection coverage (`MISSING_PEER_CRITIQUE`,
  `MISSING_CRITIC_RESPONSES`, `UNDECIDED_OWN_CARDS`, `MISSING_SELECTION`).
- **Layer 2 (Evidence Integrity & Identity)**: Verifies ledger shards and snapshot SHA-256 hashes, rejects
  symlinks/escapes (including Blueprint `sources[].path`), confirms cited entry IDs came from hash-verified
  task evidence, validates `paper_id <-> arXiv` and `paper_id <-> title` agreement (`INCONSISTENT_WORK_IDENTITY`),
  checks `read_depth` truthfulness against snapshots/cards/search rows, flags index-only citation lists
  (`INDEX_ONLY_PREVIOUS_WORK`) or enforces `--min-fetched-works`, checks independent `selection` actor
  (`SELECTOR_NOT_INDEPENDENT` error in `native_multi`), binds Blueprints to exact non-withdrawn frozen
  source card digests (`SOURCE_CARD_HASH_MISMATCH`, `SOURCE_CARD_WITHDRAWN`), and checks captured web
  cross-check evidence.
- **Layer 3 (Verification Status)**:
  - `verified`: 0 errors, `logging_enabled=true`, verified InsightPro problem+insight IDs, all `previous_work`
    backed by captured snapshots/cards, captured web cross-checks, 0 retrieval failures (and for Blueprints:
    verified source card + all sources verified + `core_mechanism_status == "preserved"`).
  - `partial`: 0 errors and logged task, but missing captured web cross-checks, `cited_only`/unverified works,
    `INDEX_ONLY_PREVIOUS_WORK` or `SOURCE_CARD_NOT_VERIFIED` warnings, non-`preserved` Blueprint status, or
    upstream API/web failures.
  - `unverified`: Validation failed, logging disabled/cleared (`--no-log` / `clean-task --evidence-only`),
    or no task evidence ledger exists.

`validate` passing confirms deterministic machine-checkable conditions only; it never substitutes for
peer/expert judgment of novelty or scientific truth.

## 3. Exporting and Cleanup

- **Export task bundle**: `insightpro_cli.py export --task-dir <dir>` merges actor shards into
  `evidence/ledger.jsonl` and generates `outputs/IDEAS.json`, `outputs/IDEA.md`, `outputs/SEARCH_LOG.md`,
  `outputs/SUMMARY.md`, `outputs/evidence_index.json`, and per-blueprint bundles under
  `outputs/blueprints/<bp_id>/` (`RESEARCH_BLUEPRINT.json`, `RESEARCH_BLUEPRINT.md`, `IDEA_CARD.json`,
  `research_record.json`, `mechanisms.json`).
- **Inspect task state**: `insightpro_cli.py task-status --task-dir <dir> --json` (lists ideas, reviews,
  blueprints, and `collaboration_coverage`).
- **Clear evidence logs**: `insightpro_cli.py clean-task --task-dir <dir> --evidence-only` deletes stored
  evidence, receipts, and exports (including Blueprint exports/receipts) while preserving drafts and
  downgrading `verification_status` to `unverified`.
