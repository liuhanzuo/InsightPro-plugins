# Ideation Methodology

InsightPro ideation aims to produce **grounded, testable research proposals** worthy of developing into
independent papers—not safe incremental tweaks or generic module combinations.

## 1. Eight-Step Ideation Sequence

While candidates may iterate across exploration and verification before locking a final card, complete
structured ideation follows eight explicit checkpoints:

1. **Locate the primary domain & scope**: Run `domains` with 2–3 technical and colloquial phrasings, open
   candidate domains with `domain <id>`, and confirm one primary domain (and optional cross-domains).
2. **Opening frontier survey (Web 1/3)**: Map recent preprints (`arxiv --sort date`) and surveys before
   deep library reading so historical bottlenecks already solved by recent papers are filtered early.
3. **Explore problems, insights & source papers**: Retrieve target-domain problems/insights and relevant
   cross-domain entries via `semantic`, `search`, `entries`, `entry`, and `paper`/`papers`.
   - **Full knowledge mode (`--knowledge-mode full`)**: When full domain context is used, export
     `full_domain_context.jsonl` via `domain-context <id>` and read the entries completely in chunks;
     never equate a completed download with having read the material.
4. **Library-vs-web cross-check (Web 2/3)**: Before locking the mechanism, audit the core problem, each
   borrowed insight, and nearest library neighbors via `web-citing` and `web-search` + `web-fetch`.
5. **Form & sharpen candidates**: Eliminate weak variants internally and develop distinct, non-trivial
   mechanisms with necessary equations, causal predictions, and failure conditions.
6. **State the core claim & run the final novelty search (Web 3/3)**: Write the claimed contribution in
   1–2 falsifiable sentences, run fresh searches targeting exact constructions/cross-field terms, and
   fetch full excerpts of closest candidates.
7. **Honest self-assessment**: Judge scientific potential independently from experimental completeness.
8. **Persist, validate, export & report**: Save via `save-idea`, check `validate --require-web-crosscheck`,
   run `export`, and present the findings, novelty verdict, unresolved risks, and artifact paths to the
   user **in the user's language**.

## 2. Core Principles & Anti-Premature-Elimination Guardrails

- **Problem and obstacle first.** Every Idea Card must target at least one concrete problem of the chosen
  domain (`problem`, verified as still open after web check), explain why solving it matters, identify
  the structural obstacle holding back prior work, and show how the proposed mechanism acts directly on
  that obstacle. Start from a problem to seek helpful mechanisms, or start from a cross-domain insight
  to unlock an open problem.
- **Insights are building blocks, not contributions.** Distilled entries summarize what existing papers
  already revealed (mechanisms, regularities, applicability conditions). Simply restating an insight or
  combining two techniques does not establish a paper contribution unless you show *how* they resolve
  the obstacle. A paper ID listed in an entry does not mean you read that paper; inspect `paper` and
  source text before citing.
- **Bold yet grounded—never eliminate prematurely for missing experiments.** Seriously pursue ideas
  that, if they hold, can yield genuinely new capabilities, methods, or scientific understanding; do **not**
  default to the safest minor tweaks or easiest-to-write-up incremental variants. Never reject or drop a
  promising direction early solely because it has not been attempted before, has no experimental results
  yet, or leaves compute budgets, dataset logistics, or hyperparameter sweeps undecided. For bolder
  hypotheses, spell out the concrete mechanism, key premises, unresolved steps, and falsifiable
  predictions; reasonable uncertainty is legitimate at the ideation stage.
- **Never mask real flaws as "bold".** Confirmed duplication of the core contribution, factual errors,
  or logical contradictions require substantive repair or replacement—calling an idea "bold" never
  excuses unresolved conceptual flaws.
- **Single clear claim.** Deliver one coherent, self-contained proposal per Idea Card rather than bundling
  multiple unrelated proposals or generating five variants of the same trick across a batch.

## 3. Six Non-Mechanical Exploration Lenses (G01–G06)

Use these perspectives flexibly to open up search directions and construct mechanisms. They are **not**
a sequential checklist, and final Idea Cards are not required to span all six:

1. **G01 — Complementary Combination:** Start from an important problem and identify mechanisms A and B
   whose applicability boundaries complement each other so their joint interaction removes an obstacle
   neither resolves alone. State *why* A and B are complementary, *how* they interact, and the independent
   value added—merely "nobody has put A and B together yet" does **not** establish novelty.
2. **G02 — Cross-Domain Transfer:** Identify structural correspondence between the target problem and a
   method or regularity from another domain. Explain why it works in the source domain, which premises
   hold directly here, and which require adaptation. The value of transfer depends on the capability or
   understanding gained, not on how heavily the original recipe was modified.
3. **G03 — Rethinking Default Premises:** Re-examine assumptions, problem formulations, or explanations
   accepted by default in the field, probe their grounds and validity limits, and ask what new methods
   or predictions emerge when a premise is relaxed, replaced, or corrected. The conclusion does not need
   to overturn all prior work to be valuable.
4. **G04 — Diagnosis, Remeasurement & Reattribution:** Start from anomalies, conflicting findings, or
   unexplained empirical regularities; isolate the causal factor via targeted controls and measurements;
   and derive principled improvements from the corrected attribution. Both positive and negative
   diagnostic outcomes can be valuable if they resolve an important question.
5. **G05 — Extending Scope & Boundaries:** Examine whether an existing method's operating unit, adaptive
   quantity, representation, or theoretical validity regime can be extended; identify what enforces the
   current ceiling and construct whatever mechanism the problem requires rather than confining yourself to
   single-parameter tuning or minimal tweaks.
6. **G06 — Direct Free Exploration:** Start directly from the domain's sharpest unresolved problem or
   unexplained observation and construct an approach beyond the patterns above (or combine several
   lenses). You need not prove G01–G05 fail, but you must still provide real literature/derivation
   grounds, substantive delta, and testable predictions.

## 4. Validation Sketch, Facts vs. Unknowns, and Mode Semantics

- **Falsifiability over protocol completeness:** `experiment` only needs a clear validation sketch capable
  of distinguishing your hypothesis from competing explanations (candidate tasks, controls, observables,
  and outcomes that would force revision under `failure_conditions`). Mark undecided compute, dataset,
  or hyperparameter choices honestly without fabricating results.
- **Explicit epistemic status:** Clearly separate (a) facts verified in retrieved abstracts/excerpts
  (stating accurate `read_depth`), (b) analytical derivations, (c) testable hypotheses awaiting
  verification, and (d) duplication risks search could not rule out.
- **Strict Single vs. Native Research (`--mode`)**:
  - `strict_single`: Conduct end-to-end exploration and validation inside one agent without calling
    subagents (if the host already has an active multi-agent/Ultra mode that cannot be disabled, disclose
    honestly).
  - `native_research`: Default interactive workflow permitting solo execution or host-native delegation
    while logging every actor under the shared `task_id`.
