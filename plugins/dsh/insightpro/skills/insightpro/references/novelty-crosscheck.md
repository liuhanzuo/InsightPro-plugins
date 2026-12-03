# Novelty Cross-Check & Honest Self-Assessment

InsightPro distils literature from its collection window and covers only part of AI venues. Recent
preprints or differently named work in adjacent fields frequently overlap promising ideas. Therefore,
full ideation requires **three distinct public literature checkpoints** (`web-search`, `web-citing`,
`web-fetch`, plus host web search if available, logged via `register-evidence`).

## Checkpoint 1 — Opening Frontier Survey (Before Deep Library Synthesis)

Gain an up-to-date map of the field so you do not build around problems that recent papers have already
solved:
- Run at least **4 query groups** across **>= 2 sources** (e.g., `arxiv` and `openalex`).
- Include **>= 2 newest-first `arxiv --sort date`** queries covering the past 6–12 months.
- Include **>= 1** query targeting recent surveys, benchmarks, or negative-result analyses.
- Record strongest current baselines and which historical problems appear already resolved.

## Checkpoint 2 — Library-vs-Web Cross-Check (Before Locking the Mechanism)

Verify every core InsightPro entry before building the full proposal around it (`library_web_crosscheck`):
- **Core problem**: Search arXiv (`--sort date`) and OpenAlex using the obstacle's concrete phrasing.
  If solved, pivot to a different problem or focus strictly on the remaining unresolved gap.
- **Borrowed insights**: Inspect key supporting papers (`paper` / `web-fetch`) and trace forward
  citations (`web-citing`) to see whether newer studies confirmed, narrowed, or overturned their
  applicability conditions.
- **Nearest neighbors & emerging direction**: Combine the problem and proposed mechanism terms (plus
  cross-field vocabulary) in **>= 3 additional query groups** across `>= 2` sources, reading abstracts/texts
  of top hits rather than judging by titles.
- Document explicitly for each item: *library claim -> web findings (URL + date) -> agreement -> adjustment*.

## Checkpoint 3 — Final Novelty Audit & Overlap Resolution (Before Saving Final Card)

1. Summarize your claimed core contribution in 1–2 falsifiable sentences (target problem, proposed
   mechanism/capability, and delta over closest prior art).
2. Run a fresh **final search** of **>= 6 query groups** targeting the *specific constructions, estimators,
   representations, or protocols* defined in your proposal:
   - Include `>= 2` queries phrased in terminology from adjacent fields or disciplines.
   - Include `>= 1` newest-first `arxiv --sort date` check covering the last 12 months.
   - Cover at least `arxiv` and `openalex` (report any API outage/rate-limit honestly and substitute).
   - Compare the closest paper inside InsightPro vs. the closest paper outside (`closest_outside_library`).
3. **Never rationalize away overlap.** If prior work achieves essentially the same core contribution,
   state the overlap explicitly and either substantively redesign/replace the idea (then re-run the final
   search) or abandon it. Renaming concepts or tweaking minor implementation details is not novelty.

## Honest Self-Assessment (`scientific_potential`)

Assess research value independently of whether experiments are already coded or budgeted:
- What genuinely new capability or understanding would exist if the core hypothesis holds?
- What is the weakest assumption or missing link?
- Give a sober, conditional verdict (`high/promising/conditional/weak`) backed by explicit comparison to
  prior art, never an ungrounded promise of paper acceptance.
