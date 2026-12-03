# Harness-Native Multi-Agent Research Semantics

InsightPro does **not** dictate fixed headcounts, static author personas, round barriers, or nested CLI
spawning. Instead, use the host harness's native collaboration primitives over one `.insightpro/tasks/<task_id>/`
workspace while preserving four core scientific and concurrency invariants.

## 1. Shared Task, Per-Actor Sharding & Dual Handoff Modes

1. The parent coordinator creates **one task** (`init-task --mode native_multi --scope "<constraints>"`) and
   generates each child's prompt via:
   `insightpro_cli.py worker-brief --task-dir <abs_dir> --actor <worker_id> --role explore|critique|revise|select|custom [--assignment "..."] [--access shared-write|return-only]`
   This carries the task's `question`, `scope`, domains, absolute CLI path, references path, and `--actor`.
2. Choose `--access` to match the worker's actual filesystem/sandbox permissions:
   - **`shared-write` (default when worker can write to `<abs_dir>`)**: Worker executes
     `insightpro_cli.py ... --task-dir <abs_dir> --actor <worker_id>` directly. Writes append only to
     `evidence/shards/<worker_id>.jsonl` and content-addressed `evidence/responses/<sha256>.json`, while
     `save-idea` acquires per-idea locks (`v001.json`, `v002.json`).
   - **`return-only` (for read-only subagents, restricted worktrees, or sandboxed explorers)**: Worker runs
     read-only queries (`--no-log` without `--task-dir`) and returns a structured JSON result through native
     host messaging (`actor`, `assignment`, `findings`, `evidence_items`, optional Idea Card / Review JSON).
     The authorized parent coordinator then records evidence via `register-evidence` / re-run with
     `--task-dir <abs_dir> --actor <worker_id>`, calls `save-idea` / `save-review --actor <worker_id>`, and
     validates.
3. Prevent premature cross-contamination during independent exploration: instruct parallel `explore` workers
   not to inspect peers' `ideas/` folders until synthesis/critique begins.

## 2. Core Collaborative Functions & Open-Ended Assignments

- Use `--role explore|critique|revise|select` for the four standard Idea-Card lifecycle phases, OR pass
  `--role custom --assignment "<focused task>" --expected-return "<format>"` for targeted verification,
  theorem checking, literature triage, or prior-art audits without unrelated Idea Card boilerplate.
- Record structured peer critique, revision, and selection events via `save-review` (which validates
  chronologically **before** persisting immutable `reviews/<id>.json` records):
  1. **Constructive Critique (`kind: "critique"`)**: Challenge framing, mechanistic gaps, edge counterexamples,
     leakage, or prior-art overlap. Incomplete experiment execution is *not* valid grounds for rejection.
  2. **Accountable Revision (`kind: "revision_response"`)**: Commit `retain`, `revise`, or `withdraw` per
     card (`retain`/`withdraw` keep target version content unchanged; accepted `revise` decisions create
     validated immutable `v(N+1)` card versions automatically).
  3. **Independent Synthesis & Selection (`kind: "selection"`)**: Rank surviving non-withdrawn cards `1..K`
     by scientific importance, mechanism novelty, prior-art separation, and falsifiability.

## 3. Transparency on Mode & Isolation

- Exports record `requested_mode`, `host_enforcement`, and `observed_actors` / `delegation_observed` so
  users always see what actually executed.
- Report honestly when subagents share a filesystem vs. sandboxed process/worktree isolation, and never
  claim native multi-agent runs are 1:1 protocol-equivalent to the paper benchmark's fixed 6x5 harness.
