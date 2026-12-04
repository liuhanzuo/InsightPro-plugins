# Deliverables, Schemas, and Three-Layer Validation

## 1. Idea Card Schema (`scripts/schemas/idea_card.schema.json`)

Schemas live in this skill's `scripts/schemas/` folder, next to `insightpro_cli.py`:
`idea_card.schema.json` for cards, `review.schema.json` for `critique`, `revision_response` and `selection`
reviews (read it before writing a review file for `save-review`), plus `evidence_record`, `task` and
`validation_report`.

Every saved Idea Card requires all 8 core fields (non-empty) plus optional Core provenance metadata:

- `title`: concise, specific research title.
- `problem`: target obstacle, why it matters, and at least one verified InsightPro **problem** entry ID
  retrieved during the current task (`<domain>-P<nnnn>`), plus web status check.
- `mechanism`: concrete approach with necessary equations/operations, citing at least one verified
  InsightPro **insight** entry ID (`<domain>-I<nnnn>`) and source domain(s).
- `previous_work`: list of **at least 3** works, each containing:
  `title`, `url`, `read_depth`, `source_location`, `overlap`, `difference` (plus optional `paper_id`,
  `evidence_id`). Never claim `full_text` (including `full_text_excerpt`) if only an abstract,
  InsightPro structured card, or truncated `web-fetch` slice was read—use `excerpt`, `partial_text`,
  `abstract`, `metadata`, or `structured_card` instead.
- `novelty_check`: object with `search_queries`, `closest_work`, `already_done_test`,
  `remaining_contribution`, `unresolved_risks` (and recommended web cross-check fields `final_search`,
  `closest_outside_library`, `library_web_crosscheck`).
- `experiment`: concrete falsifiable validation sketch (marking undecided parameters honestly).
- `failure_conditions`: observations or theoretical counterexamples that would overturn the hypothesis.
- `scientific_potential`: honest verdict, strongest grounds, weakest links, and key conditions.

## 2. Three-Layer Validation Tiers

Run `insightpro_cli.py save-idea --task-dir <dir> --file <card.json>` and
`insightpro_cli.py validate --task-dir <dir> [--require-web-crosscheck]`:

- **Layer 1 (Structure)**: Checks non-empty required fields, >=3 complete `previous_work` records,
  `novelty_check` keys, and review invariants (`retain`/`withdraw` immutability, unique active selection
  ranks).
- **Layer 2 (Evidence Integrity)**: Verifies ledger files and content-addressed snapshot SHA-256 hashes,
  rejects symlinks/escapes, confirms every cited InsightPro entry ID came from hash-verified retrieved
  evidence in the current task, and classifies external `previous_work` items as `captured`,
  `cited_only`, or `unverifiable`.
- **Layer 3 (Verification Status)**:
  - `verified`: 0 errors, `logging_enabled=true`, verified InsightPro problem+insight IDs, all `previous_work`
    backed by captured snapshots/cards, web cross-check fields present, 0 retrieval failures.
  - `partial`: 0 errors and verified InsightPro IDs, but some external works are `cited_only`, web
    cross-check fields are incomplete, or upstream API/web failures occurred.
  - `unverified`: Validation failed, logging was disabled/cleared (`--no-log` / `clean-task`), or no
    task evidence ledger exists.

`validate` passing confirms deterministic machine-checkable conditions only; it never substitutes for
peer/expert judgment of novelty or scientific truth.

## 3. Exporting and Cleanup

- **Export task bundle**: `insightpro_cli.py export --task-dir <dir>` merges actor shards into
  `evidence/ledger.jsonl` and generates `outputs/IDEAS.json`, `outputs/IDEA.md`, `outputs/SEARCH_LOG.md`,
  and `outputs/SUMMARY.md`.
- **Inspect task state**: `insightpro_cli.py task-status --task-dir <dir> --json`
- **Clear evidence logs**: `insightpro_cli.py clean-task --task-dir <dir> --evidence-only` deletes
  stored evidence while preserving drafts and downgrading `verification_status` to `unverified`.
