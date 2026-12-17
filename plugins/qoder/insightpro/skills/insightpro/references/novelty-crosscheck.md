# Novelty Cross-Check, Retrieval Craft & Honest Self-Assessment

InsightPro distills literature from its collection window and covers only part of AI venues. Recent
preprints or differently named work in adjacent fields frequently overlap promising ideas. Therefore,
full ideation requires **three distinct public literature checkpoints** (`web-search`, `web-citing`,
`web-fetch`, or host web search logged via `register-evidence`). Finding zero hits or hitting a rate
limit never constitutes proof of novelty—record outages honestly and switch sources.

## Checkpoint 1 — Opening Frontier Survey (Before Deep Library Synthesis)

Build an up-to-date map of active baselines and already-solved bottlenecks before locking problems in
InsightPro:
- Run at least **4 query groups** across **>= 2 sources** (e.g., `arxiv` and `openalex`).
- Include **>= 2 newest-first `arxiv --sort date`** queries covering preprints from the past 6–12 months.
- Include **>= 1** query targeting recent surveys, benchmarks, or negative-result analyses.
- Document strongest recent methods and outdated historical problems in the Opening Survey section of
  `SEARCH_LOG.md`. Use this survey to sharpen problem framing—not to lift ready-made web ideas without
  grounding in InsightPro problem/insight evidence.

## Checkpoint 2 — Library-vs-Web Cross-Check (Before Locking the Mechanism)

Verify every core InsightPro entry before building the full proposal around it (`library_web_crosscheck`):
- **Core problem**: Search arXiv (`--sort date`, `>= 1` newest-first query) and OpenAlex using the
  obstacle's concrete phrasing. If recently solved, pivot to an open problem or target strictly the
  remaining unresolved bottleneck.
- **Borrowed insights**: Inspect supporting papers via `paper`, trace forward citations (`web-citing`),
  and fetch key originals via `web-fetch` to verify whether later work confirmed, qualified, or
  overturned the insight's applicability conditions.
- **Nearest library neighbors**: Trace forward citations (`web-citing`) and newest-first claim searches
  on the closest papers returned by InsightPro to uncover follow-up work outside the library.
- **Emerging direction**: Combine problem terms, borrowed insight terms, and cross-field vocabulary into
  **>= 3 additional query groups** across `>= 2` sources to detect active parallel efforts early; read
  abstracts/excerpts rather than titles alone.
- Record each comparison as:
  `{entry_or_paper_id, library_claim, web_findings (URL + date), agreement, adjustment}`. When library
  distillations and a primary paper you actually read disagree, follow the primary paper and state why.

## Checkpoint 3 — Final Novelty Audit & Overlap Resolution (Before Saving Final Card)

1. **State the core contribution in 1–2 falsifiable sentences**: target problem, proposed mechanism or
   capability, and explicit delta over closest prior art.
2. **Run a fresh final search** of **>= 6 query groups** without reusing Checkpoint 1–2 conclusions:
   - Query the *specific constructions, measures, estimators, representations, or protocols* defined in
     your idea rather than broad domain labels.
   - Include `>= 2` queries written in terminology of adjacent fields or another discipline.
   - Include `>= 1` newest-first `arxiv --sort date` check covering the last 12 months.
   - Cover at least `arxiv` and `openalex` (substitute other public sources on transient errors).
   - Compare the closest paper inside InsightPro vs. the closest paper outside (`closest_outside_library`):
     verify whether external preprints match your core claim more closely than library entries.
3. **Never rationalize away overlap.** Compare research question, core operations, mechanism, and main
   conclusions—differing titles, terminology, or application domains do not establish novelty, nor does
   "nobody combined X and Y yet". If prior work achieves the same core contribution, disclose the overlap,
   substantively redesign or replace the idea (then re-run Checkpoint 3), or abandon it. Keep unresolved
   duplication risks explicit without downplaying nearest neighbors.

## Public Retrieval Craft & Deep Source Reading

- **arXiv query syntax:** `web-search --source arxiv` joins unquoted terms with implicit `AND` across all
  fields. Long multi-word queries often return zero hits—keep queries to **2–4 specific terms** or quoted
  phrases, or write explicit syntax such as `abs:"early exit" AND abs:"reasoning"`.
- **Citation index lag fallback:** `web-citing` (OpenAlex primary, Semantic Scholar fallback) lags new
  preprints by weeks and misses uncited concurrent work. When `web-citing` returns zero hits for a recent
  paper, search its core claim or title keywords on `web-search --source arxiv --sort date`.
- **Inspect primary texts via `web-fetch` (`--start`, `--chars`, `--find`):** Fetch and read actual
  relevant passages (abstracts + Method/Results) for **`>= 3` key `previous_work` sources** whenever
  publicly reachable rather than relying solely on search index snippets. Record accurate `read_depth`
  and `source_location` (`truncated: true` does not cover the entire paper).
- **Enforce `--require-web-crosscheck` before export:** Always pass `--require-web-crosscheck` on final
  `save-idea` / `validate` runs (and `--min-fetched-works 3` when direct source reading is mandatory) so
  incomplete novelty audits cannot slip past as warnings.

## Honest Self-Assessment (`scientific_potential`)

Support every self-assessment with concrete prior-art comparison rather than self-assigned numerical
scores:
- Assuming the core proposal holds, what substantive new capability or understanding does it add?
- What are the strongest current grounds, the weakest assumption/missing link, and key verification
  conditions?
- Give a sober, conditional verdict (`high` / `promising` / `conditional` / `weak`)—never promise paper
  acceptance and never evaluate every candidate optimistically, yet do not penalize research potential
  merely because experiments are unrun.
