# Research Blueprint Expansion (Optional / Incremental)

When the user asks to expand a selected Idea Card into a complete technical proposal or paper design
document, preserve provenance strictly:

## Core Invariants

1. **Preserve the source card.** Freeze a specific validated Idea Card version (`ideas/<id>/vNNN.json`, citing exact `idea_id`, `version`, and `verification_status`) verbatim; do not silently swap mechanisms or narrow the claim while expanding prose. Clarify explicitly that Core deterministic `validate` checked that immutable card version and its evidence ledger (not Blueprint prose).
2. **Distinguish historical evidence vs. writing-stage additions.** Any derivation, bridge, assumption, or
   proposed parameter introduced while writing the Blueprint—rather than recorded in the task's
   `ideas/`, `reviews/`, or `evidence/`—must be explicitly labeled as a **writing-stage addition**.
3. **Reuse existing evidence lightly.** Rely on already captured InsightPro entries, paper cards, and web
   receipts; issue targeted follow-up lookups only to resolve newly surfaced citation gaps or contradictions.
4. **Honest mechanism status.** Track `core_mechanism_status` as `preserved`, `uncertain`, or
   `needs_revision`. If elaboration exposes a fatal flaw or prior-work overlap, mark `needs_revision`
   and return to ideation rather than writing around the contradiction.

## Nine-Section Structure

1. **Title and core claim**
2. **Why we propose this idea: from problem and insight to design** (`problem -> bottleneck -> borrowed insights -> structural link -> design -> claim`)
3. **Problem definition** (objects, inputs/outputs, scope, assumptions)
4. **Full elaboration of the method** (pipeline, states, objectives, equations/pseudocode, necessity vs. replaceable choices)
5. **A concrete example** (walkthrough or thought experiment; mark hypothetical numbers explicitly)
6. **Substantive differences from the closest prior work**
7. **Initial validation plan** (hypotheses, controls, observables, falsifying outcomes)
8. **Contribution, scope boundaries, and open questions**
9. **Additions relative to the original card** (explicit list of additions + `core_mechanism_status`)

Keep concrete `evidence_ids` and exact `read_depth` for every source cited in the Blueprint.
