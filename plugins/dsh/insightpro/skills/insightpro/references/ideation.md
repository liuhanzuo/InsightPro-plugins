# Ideation Methodology

InsightPro ideation aims to produce **grounded, testable research proposals** worthy of developing into
independent papers—not incremental tweaks or generic combinations.

## 1. Core Principles

- **Problem and obstacle first.** Every Idea Card must target at least one concrete problem of the chosen
  domain (`problem`), explain why solving it matters, identify the structural obstacle holding back prior
  work, and show how the proposed mechanism acts directly on that obstacle.
- **Insights are building blocks, not contributions.** InsightPro entries summarize what existing work has
  already established (mechanisms, regularities, and applicability conditions). Repeating an insight or
  combining two techniques without explaining *why* they interact to eliminate an obstacle is insufficient.
- **Bold yet grounded.** Pursue ideas capable of creating genuinely new capabilities, methods, or scientific
  understanding. Do not eliminate a strong hypothesis simply because experiments have not yet run or
  compute/dataset logistics remain undecided. At the same time, if literature checks reveal core
  duplication, factual errors, or logical contradictions, fix them substantively rather than calling the
  flaw "bold".
- **Single clear claim.** Deliver one coherent, self-contained proposal per Idea Card rather than bundling
  unrelated tricks into a single card.

## 2. Six Non-Mechanical Exploration Lenses (G01–G06)

Use these perspectives flexibly to explore domains, retrieve mechanisms, and challenge assumptions. They
are **not** a sequential checklist, and one Idea Card does not need to cover all six:

1. **G01 — Complementary Combination:** Identify mechanisms A and B from existing work whose
   applicability boundaries complement each other so their interaction removes an obstacle neither fixes
   alone.
2. **G02 — Cross-Domain Transfer:** Map a structural mechanism or theoretical tool from another domain
   onto the target problem; make explicit which premises hold directly and which require adaptation.
3. **G03 — Rethinking Default Premises:** Question standard problem formulations, assumptions, or
   explanations accepted by default in the domain; explore what new designs or predictions emerge when a
   premise is relaxed or corrected.
4. **G04 — Diagnosis, Remeasurement & Reattribution:** Start from conflicting empirical regularities or
   anomalies, isolate the causal factor via targeted controls/measurements, and derive improvements from
   the corrected understanding.
5. **G05 — Extending Scope & Boundaries:** Expand an existing method's operating unit, adaptive variable,
   representation, or theoretical validity regime by removing the bottleneck confining its current boundary.
6. **G06 — Direct Free Exploration:** Start directly from the domain's sharpest unresolved tension or
   unexplained observation and construct a mechanism beyond the patterns above.

## 3. Strict Single vs. Native Research Execution

- **Strict Single (`--mode strict_single`)**: Intended when the user asks a single agent (without
  delegating to sub-agents) to conduct end-to-end ideation and validation. Respect this constraint unless
  the host harness is already running under a user-activated delegation/Ultra mode that the plugin cannot
  disable—in which case report the true execution mode transparently.
- **Native Research (`--mode native_research`)**: Default interactive mode. You may work solo or let
  the host harness delegate literature reading or independent exploration while tracking all actions under
  the same task ID.

## 4. Separating Facts, Inferences, and Unknowns

- State which claims come directly from retrieved abstracts/full-texts (specifying `read_depth`), which
  are your analytical derivations, and which remain testable hypotheses.
- Experimental plans (`experiment`) only need a concrete validation sketch capable of falsifying the core
  claim (controls, metrics, observables, and what outcomes would refute the hypothesis); explicitly label
  undecided budgets, datasets, or hyperparameters without fabricating results.
