# Independent Three-Axis Review Rubric

Use this host-agnostic rubric when evaluating candidate Idea Cards (`--role select`, independent `--role custom` review passes, or calibration audits). Pair it with `references/collaboration.md` (critiques are evidence leads, not votes) and `references/deliverables.md` (deterministic verification tiers vs. scientific merit).

## 1. Three Evaluation Axes (1–5 Integer Scale, or `null` if Unassessable)

Evaluate every surviving (non-withdrawn) card independently on three orthogonal axes (`supported`, `provisional`, or `insufficient_information` -> `null`; never substitute `1` when unassessable):

### N — Potential Originality (Weight 40%)

After deducting what closest prior work already achieves (`novelty_check` + verified `previous_work`), assess the remaining increment without lowering the score merely because experiments are unrun:

| Score | Anchor |
|---|---|
| `1` | Specific evidence shows the core contribution is already covered under the same or equivalent conditions, leaving no meaningful new knowledge or capability. |
| `2` | Identifiable differences exist, but remain mainly direct substitutions, routine combinations, parameter tweaks, or setting swaps without non-trivial new understanding or capability. |
| `3` | A specific, non-trivial research increment forms a testable new question or improvement, though the advance stays mainly within an existing line of work. |
| `4` | Relative to closest work, provides a substantive new mechanism, explanation, construction, or evidential perspective shifting key trade-offs or understanding. |
| `5` | Specific comparison with key neighbors supports a major leap in knowledge or capability (crossing an established boundary, changing the core explanation, or opening a blocked direction). |

### I — Contribution and Importance (Weight 40%)

Assuming the card's research goal is reliably achieved, assess how large the field advance is—never marking down a genuine breakthrough in a niche field for smaller audience size:

| Score | Anchor |
|---|---|
| `1` | Even if achieved, produces no identifiable value in knowledge or capability, or the problem premise is refuted with no remaining valuable goal. |
| `2` | Identifiable benefit, but very limited advance; even on success, key field bottlenecks or understanding barely change. |
| `3` | Answers a clear question worth studying or improves a meaningful practical step with bounded depth or scope. |
| `4` | Attacks an important bottleneck or key gap; success brings substantive advance with a concrete, credible path to use. |
| `5` | Success removes a key field obstacle, changes important understanding, or unlocks a previously blocked capability under explicitly supported conditions. |

### S — Soundness of the Card's Argument (Weight 20%)

Trace the checkable chain (`premise -> key operation -> expected outcome`) and locate the weakest link inside the declared target scope:

| Score | Anchor |
|---|---|
| `1` | Clear evidence contradicts central logic: conflict with a necessary condition, circular reasoning, information leakage, an unobtainable core dependency, or a decisive counterexample. |
| `2` | Central mechanism contains a major unsupported leap or missing necessary link between method and target effect. |
| `3` | Causal chain is largely self-consistent with identifiable supporting reasons and testing direction, though key mechanism links or boundaries need clarification. |
| `4` | Key connections are supported cleanly and method capability matches claim boundaries; remaining open boundaries do not undermine the central argument. |
| `5` | Core argument is complete and self-consistent, necessary reasoning is checkable, assumptions and scope match, and direct counterexamples are handled reasonably (explicitly stated testable assumptions awaiting validation are allowed). |

## 2. Anti-Conservatism & Verification Discipline

- **Do NOT penalize unrun or heavyweight experiments**: Not having executed experiments yet—or proposing a demanding evaluation plan—is **never** a soundness defect. Penalize hand-waving, contradictions, circular leakage, and missing necessary links, not ambition.
- **Keep axes independent**: Do not let one issue mechanically drag down all three axes; do not treat honestly disclosed risks as realized failures or fill in missing mechanisms for authors.
- **Separate verification status from quality**: Check `validate` `verification_status` (`verified` / `partial` / `unverified`) and `read_depth` truthfulness before relying on cited prior work. Never treat `source_card_available: false` metadata stubs as full-text evidence—mark unverified key comparisons `provisional` instead of inventing scores.
- **Independent judgment**: Treat earlier peer critiques (`reviews/`) as evidence leads to verify directly against the card and captured ledger, never as votes or score averages.

## 3. Deterministic Composite Formula

For assessed integer scores `(N, I, S)` in `{1..5}` (`N` and `I` contribute 80% combined; `S` contributes 20%):

```text
weighted_mean_5 = 0.40 * N + 0.40 * I + 0.20 * S      # range 1.00 .. 5.00
score_100       = 10 * N + 10 * I + 5 * S - 25        # range 0 .. 100 (= 25 * (weighted_mean_5 - 1))
```

## 4. Selection & Reporting Format

When delivering independent reviews or final selection (`--role custom` / `--role select` via `scripts/schemas/review.schema.json`):
- Record `(N, I, S)`, evidence status (`supported` / `provisional` / `insufficient_information`), `weighted_mean_5`, `score_100`, candidate `verification_status`, strongest supporting evidence IDs, and concrete disqualifiers or falsification conditions per `idea_id`.
- Gate broken (`S <= 2`) or ungrounded candidates explicitly when ranking surviving candidates—otherwise rank surviving candidates primarily by `score_100` (prioritizing `N + I`) into `rank: 1..K` without altering original card text.
