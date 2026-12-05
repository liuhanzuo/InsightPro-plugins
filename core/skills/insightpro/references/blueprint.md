# Research Blueprint Expansion & Provenance Lock

When expanding a selected, validated Idea Card (`ideas/<id>/vNNN.json`) into a complete Research Blueprint,
answer two core questions so domain peers can understand the exact mechanism, judge its contribution, and
run initial validation directly from the document: **(1) Why we propose this idea** (auditable problem ->
obstacle -> insight -> design chain) and **(2) How exactly the idea works**.

Schema: `scripts/schemas/blueprint.schema.json`. Persist via `save-blueprint`, verify with
`validate --blueprint-id`, and render via `export`.

## 1. Core Writing Principles

1. **Preserve the original card verbatim.** Freeze an exact non-withdrawn card version (`source_idea_id`
   + `source_version` + `source_content_sha256`). Keep its core problem, scientific claim, mechanism,
   contribution target, and scope intact; label every formalization, design choice, or argument introduced
   during writing in `writer_additions` rather than rewriting history as earlier ideation thought.
2. **Preserve boldness; never present open steps as solved.** Do not shrink a novel mechanism into a timid
   engineering optimization because experiments are unrun or compute budgets remain undecided. Equally,
   never disguise unresolved steps or hypothetical parameters as proven results or optimal measurements.
3. **Strict separation of facts, inferences, designs, and hypotheses.** Do not fabricate proofs,
   experimental numbers, citations, or dataset properties. Treat peer critiques from `reviews/` as
   reference arguments—not automatic facts accepted by the original author.
4. **Honest status and return-to-ideation gate.** Set `core_mechanism_status` to `preserved`, `uncertain`,
   or `needs_revision`. If elaboration exposes an irreconcilable contradiction, prior-work coverage, or a
   need to alter the core mechanism, state the issue explicitly and set `core_mechanism_status: "needs_revision"`
   (returning to ideation via `save-review` / `save-idea` rather than silently swapping ideas).
5. **Form fits research type.** Choose definitions, derivations, algorithms, diagnostics, or evaluation
   constructions suited to theoretical, empirical, or diagnostic research—never force a boilerplate
   model-training loop onto non-training work.

## 2. Light Confirmation of Earlier Evidence

Earlier ideation and review stages already ran discovery and novelty checks. Reuse the frozen card, task
`reviews/`, and captured ledger `evidence/` (recording cited `evidence_id`s and task-relative `path`s in
`sources[]`) instead of re-reading every paper or repeating broad novelty audits. Issue targeted `entry`,
`paper`, or `web-fetch` lookups only when elaborating a step exposes a citation mismatch, contradiction,
or ungrounded new premise; disclose anything still unconfirmed in `unresolved`. Never fabricate `full_text`
claims from API cards or truncated snippets—Core L2 enforces depth truthfulness on every Blueprint source.

## 3. Required Nine-Section Structure (`sections[]`, 1..9, >= 80 chars prose each)

1. **Title and core claim**: Concise research title and short accessible paragraph stating problem solved,
   core mechanism, and capability/understanding expected—avoid listing unexplained module buzzwords.
2. **Why we propose this idea: from problem and insight to design**: Trace a continuous scientific line:
   *(a)* Where does the problem come from (verified entry IDs, source domain, scope)? *(b)* Where are
   existing methods concretely stuck (from actually read work—no vague "room for improvement")? *(c)* Which
   insights open a path (IDs, domains, mechanisms, applicability conditions)? *(d)* Why does the structural
   or causal connection transfer (note what adapts vs. remains conjectural)? *(e)* How do insights map onto
   concrete operations/objectives/rules (distinguishing evidence-backed constraints from writer choices)?
   *(f)* What testable new claim follows?
3. **Problem definition**: Object of study, applicable scenarios, inputs, outputs, known conditions, and key
   assumptions matching Section 2.
4. **Full elaboration of the method**: Give the overall pipeline first, then detail each step in execution
   order (inputs -> operation -> outputs -> downstream consumer), separating reused components from new
   contributions. Specify states, inter-module messages, decision rules, objectives, update/inference paths,
   or proof derivations concretely with equations/pseudocode/symbol definitions. **Never hand-wave core
   mechanics with vague phrases such as "design a better module", "joint optimization", or "adaptive
   selection".** State which choices are necessary for the mechanism vs. replaceable alternatives, and keep
   unproved steps or open technical conditions explicit.
5. **A concrete example**: Walk through intermediate states and expected behavior on a small concrete
   input (or counterexample / thought experiment for theory/diagnostics), explicitly contrasting how prior
   methods behave on the same scenario. Mark hypothetical numbers explicitly.
6. **Substantive differences from the closest prior work**: Compare research question, core operations,
   applicability premises, and resulting capabilities/conclusions against nearest neighbors from earlier
   novelty audits; separate genuine increment from implementation detail and retain unruled-out overlap risks.
7. **Initial validation plan**: Propose what to test first (tasks, data, controlled settings, baselines,
   controls/ablations, observables). State separately **(i) observations supporting the claim**, **(ii)
   observations falsifying it**, and **(iii) ambiguous outcomes needing follow-up**; avoid forced magic
   thresholds or fabricated results.
8. **Contribution, scope boundaries, and open questions**: Separate what is **settled in design**, **scientific
   hypotheses needing test**, and **unresolved technical steps**—never replace concrete open issues with
   "more experiments are needed" or promise paper acceptance.
9. **Additions relative to the original card**: Enumerate every formalization, implementation choice, source,
   or validation addition introduced at writing time (`writer_additions`), explicitly judge whether the core
   mechanism is preserved (`core_mechanism_status`), and state whether a return to ideation is required.

## 4. Persistence, Pre-Check & Export

- **Pre-submission 7-point self-check**: *(1)* Can a domain reader trace problem -> insight -> design?
  *(2)* Does every core step cite motivation or an explicit hypothesis? *(3)* Are any core mechanics left so
  vague a reader must invent them? *(4)* Are writing additions/hypothetical values distinguished from facts?
  *(5)* Does validation target the true core claim and include falsifying outcomes? *(6)* Do citations and
  `reading_depth` match captured evidence? *(7)* Are unresolved contradictions exposed instead of papered over?
- **Save & validate**:
  ```bash
  python3 insightpro_cli.py --task-dir <abs_dir> save-blueprint --file blueprint.json \
    --source-idea-id <id> --source-version <N> --actor <writer_id>
  python3 insightpro_cli.py --task-dir <abs_dir> validate --blueprint-id <bp_id>
  python3 insightpro_cli.py --task-dir <abs_dir> export
  ```
- **Deterministic outputs**: `export` bundles `RESEARCH_BLUEPRINT.json`, `RESEARCH_BLUEPRINT.md`,
  verbatim frozen `IDEA_CARD.json`, `research_record.json`, and `mechanisms.json` (linking to
  `outputs/evidence_index.json`) under `outputs/blueprints/<bp_id>/`, plus an index line in
  `outputs/SUMMARY.md`. Passing `validate` checks structural/evidence binding only—not
  mathematical proof or scientific validity of Blueprint prose.
