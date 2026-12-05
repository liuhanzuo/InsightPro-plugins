# Harness-Native Multi-Agent Research Semantics

InsightPro does **not** dictate fixed headcounts, static author personas, round barriers, or nested CLI
spawning. Instead, use the host harness's native collaboration primitives over one `.insightpro/tasks/<task_id>/`
workspace while preserving scientific rigor, independence, and concurrency invariants.

## 1. Shared Task, Per-Actor Sharding & Dual Handoff Modes

1. The parent coordinator creates **one task** (`init-task --mode native_multi --scope "<constraints>"`) and
   generates each child's prompt via:
   `insightpro_cli.py worker-brief --task-dir <abs_dir> --actor <worker_id> --role explore|critique|revise|select|blueprint|custom [--assignment "..."] [--access shared-write|return-only]`
   This carries the task's `question`, `scope`, `knowledge_mode`, domains, absolute CLI path, references
   path, and `--actor`. (When `knowledge_mode == "full"`, workers should also export and read
   `full_domain_context.jsonl` completely in chunks via `domain-context`.)
2. Choose `--access` to match the worker's actual filesystem/sandbox permissions:
   - **`shared-write` (default when worker can write to `<abs_dir>`)**: Worker executes
     `insightpro_cli.py ... --task-dir <abs_dir> --actor <worker_id>` directly. Writes append only to
     `evidence/shards/<worker_id>.jsonl` and content-addressed `evidence/responses/<sha256>.json`, while
     `save-idea` / `save-blueprint` acquire per-artifact locks (`v001.json`, `v002.json`).
   - **`return-only` (for read-only subagents, restricted worktrees, or sandboxed explorers)**: Worker runs
     read-only queries (`--no-log` without `--task-dir`) and returns a structured JSON result through native
     host messaging (`actor`, `assignment`, `findings`, `evidence_items`, optional Idea Card / Review /
     Blueprint JSON). The authorized parent coordinator records evidence via `register-evidence` / re-run
     with `--task-dir <abs_dir> --actor <worker_id>`, persists artifacts via `save-idea` / `save-review` /
     `save-blueprint --actor <worker_id>`, and validates.
3. **Prevent premature cross-contamination during exploration**: instruct parallel `explore` workers not to
   inspect sibling workers' `ideas/` folders until synthesis/critique begins.

## 2. Collaborative Research Roles & Accountable Invariants

Use `--role explore|critique|revise|select|blueprint` for structured research lifecycle stages, OR pass
`--role custom --assignment "<focused task>" --expected-return "<format>"` for targeted verification,
theorem checking, literature triage, or prior-art audits without Idea Card boilerplate.

Record peer critique, revision, and selection chronologically via `save-review` (which validates **before**
persisting immutable `reviews/<id>.json` records):

1. **Constructive Peer Critique (`kind: "critique"`)**:
   - Focus on comparing scientific questions, mechanisms, differences from nearest neighbors, edge
     counterexamples (specifying conditions and reasoning), and key assumptions.
   - **Anti-noise rule**: Do **not** manufacture negative comments just to satisfy a count; genuine
     strengths, focused open uncertainties, or cross-card inspirations are valuable feedback.
   - **Anti-conservatism rule**: Bold, grounded directions are encouraged. Not having executed experiments
     yet—or having an unbudgeted/heavyweight experimental plan—is **not** a logical flaw and never valid
     grounds to reject an idea. Conversely, real contradictions, prior-work overlap, circular leakage, and
     untestable claims must be flagged explicitly.
   - **Peer ownership invariant**: Critique peers' cards only (`target_actor`, if provided, must match card
     owner; self-critique is rejected as `SELF_CRITIQUE` in `native_multi`).
2. **Accountable Revision Response (`kind: "revision_response"`)**:
   - Read all relevant critiques and respond point-by-point to every critic: explain clearly why you
     accept a critique (and what changed) or why you rebut it with concrete technical grounds.
   - **Defend bold, sound ideas**: Disregard objections resting solely on "there are no experimental results
     yet", keep experimental plans framed around falsifiability, and do **not** mechanically narrow a bold,
     logically sound proposal into minor implementation tweaks to appease reviewers.
   - **Fix real flaws or withdraw cleanly**: Substantive mathematical errors, prior-work duplication, or
     circular leakage must be resolved (`revise`) or withdrawn (`withdraw` with an explicit reason)—never
     retain a broken card merely to inflate headcount.
   - **Action & ownership invariant**: Handle only your own cards (`DECISION_ACTOR_MISMATCH` in
     `native_multi`). Respond explicitly to every peer critic inside `"responses": [{"critic": "...", "response": "..."}]`,
     keep `retain`/`withdraw` original card content unchanged, and revise/decide all own active cards (`--strict-collaboration`
     enforces full `responses[]` and own-card decision coverage). Accepted `revise` decisions automatically materialize validated immutable `v(N+1)` versions.
3. **Independent Synthesis & Selection (`kind: "selection"`)**:
   - Apply the Three-Axis rubric (`references/review-rubric.md`: 40% Novelty, 40% Importance, 20% Soundness) when comparing surviving cards.
   - **Critiques are evidence leads, NOT votes**: Judge every surviving non-withdrawn card independently on
     the merits, and verify contentious claims or prior-work overlap with your own lookups if needed.
   - **Anti-bias ranking rule**: Never rank by author identity, endorsement count, or size of revisions.
     **Prioritize Novelty and Importance first**, then evaluate **Soundness** (logical self-consistency,
     explicit assumptions, and falsifiability—never experimental completeness or unwritten budgets).
   - **Immutability & independence**: Keep candidate card texts unchanged (never rewrite, merge, or invent
     cards at selection time). Rank `1..K` before any external evaluation, using an independent selector
     `actor` (`SELECTOR_NOT_INDEPENDENT` rejects author-selectors in `native_multi` and `--strict-collaboration`).
   - **Completeness gate**: Use `validate --task-dir <dir> --strict-collaboration` before final `export` (or inspect `collaboration_coverage` in `task-status --json`) when enforcing peer critiques on all cards, full critic `responses[]`, decisions on all cards, and independent selection.
4. **Research Blueprint Authoring (`--role blueprint`)**:
   - Expands a validated Idea Card (`ideas/<id>/vNNN.json`) into a self-contained 9-section engineering/research
     design using `references/blueprint.md`, preserving core mechanism verbatim while labeling all
     writing-stage additions explicitly.

## 3. Transparency on Mode & Isolation

- Exports record `requested_mode`, `host_enforcement`, and `observed_actors` / `delegation_observed` so
  users always see what actually executed.
- Report honestly when subagents share a filesystem vs. sandboxed process/worktree isolation, and never
  claim native multi-agent runs are 1:1 protocol-equivalent to offline paper benchmarks.
