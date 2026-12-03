---
name: find-domain
description: "InsightPro: find which of 856 AI research domains a research question belongs to (ranked by meaning, not keywords) and preview a domain's distilled insights and open problems, with entry ids and supporting-paper counts. Use when the user asks which research area or subfield a question falls under, wants a quick map of a field's known mechanisms and open problems, or wants to pick a domain before generating ideas."
argument-hint: "<research question or topic>"
allowed-tools: Bash("${CLAUDE_SKILL_DIR}/scripts/insightpro.py" *), Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/insightpro.py" *)
---

# Find an InsightPro research domain

InsightPro organises ten years of AI papers into 856 research domains. For each domain it distils
**insights** (mechanisms and regularities, with the conditions under which they hold) and
**problems** (recurring bottlenecks and open challenges). Every entry links back to its source papers.

## The client

All lookups go through the bundled read-only client `scripts/insightpro.py` (Python 3 standard
library, no API key). Run it as:

- Claude Code: `"${CLAUDE_SKILL_DIR}/scripts/insightpro.py" <command> ...`
- Other agents (Codex etc.): `python3 <this skill's folder>/scripts/insightpro.py <command> ...`

It needs outbound HTTPS to `https://insightpro-api.einsia.ai` (override with `--base` or
`INSIGHTPRO_API_BASE_URL`). In a sandbox without network access the request fails: say so and ask
the user to allow network access; never invent results.

## Procedure

1. **Search domains by meaning, with two or three phrasings.**
   `insightpro.py domains "<question in plain words>"`
   Colloquial phrasings can rank poorly, so also search with the technical terms the literature
   would use (for example "stop thinking when sure" becomes "early exit adaptive computation
   confidence-based termination"). Compare the lists. A domain that appears high in several lists,
   and whose listed closest entries actually match the question, is the best candidate.
   If you already know part of a domain's name: `insightpro.py names <keywords>`.
2. **Open the top two or three candidates.**
   `insightpro.py domain <domain_id>` prints counts plus the top insights and problems by
   supporting papers. Read the statements, not just the domain name.
3. **Go deeper only as needed.**
   - More entries: `insightpro.py entries <domain_id> --kind problem --sort paper_count --limit 20`
     (and `--kind insight`, `--offset N` for the next page).
   - Entries close to the question inside one domain:
     `insightpro.py semantic "<description>" --domain <domain_id> --kind insight`.
     Always pass `--domain`: searching all domains at once by meaning is much less precise.
   - Exact terms or acronyms (LoRA, KV cache, RLVR): `insightpro.py search "<terms>" --domain <id>`.
   - One entry in full, with member evidence and when it works or fails: `insightpro.py entry <entry_id>`.

## How to report

- Name the recommended domain(s) by id and title, with counts, and say why they fit. If the
  question spans several domains, say which is the main one and which are useful cross-domain sources.
- Quote the most relevant problems and insights with their entry ids (for example
  `adaptive-compute-termination-P0138`) and supporting-paper counts. `paper_count` is the number of
  supporting papers in the library, not an external citation count.
- Entries are distillations of the literature at collection time: an old problem may since have
  been solved, and an insight is not a new contribution by itself. Point to source papers
  (`insightpro.py paper <id>`) when the user needs to verify a claim.
- The library covers only part of the AI conference literature. Absence from InsightPro does not
  mean something has not been done.

For a full research run that ends in one developed idea, use the `ideate` skill instead.
