---
name: search
description: "InsightPro: look up distilled research insights, open problems and source papers from the InsightPro AI-literature library: search by meaning or by exact terms, read an entry with its member evidence (when it works / fails), and read paper records by InsightPro id or arXiv id. Use when the user asks what the literature knows about a mechanism or bottleneck, wants prior work or evidence for a claim, or gives an InsightPro entry id, paper id or arXiv id."
argument-hint: "<mechanism, problem, entry id, paper id or arXiv id>"
allowed-tools: Bash("${CLAUDE_SKILL_DIR}/scripts/insightpro.py" *), Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/insightpro.py" *)
---

# Search InsightPro insights, problems and papers

InsightPro distils ten years of AI papers into 105k entries across 856 domains: **insights**
(mechanisms and regularities with their conditions) and **problems** (recurring bottlenecks).
Each entry lists its supporting papers, and 256k papers have structured records (thesis, problem,
insight, works-when / fails-when, headline result).

## The client

Run the bundled read-only client `scripts/insightpro.py` (Python 3 standard library, no API key):

- Claude Code: `"${CLAUDE_SKILL_DIR}/scripts/insightpro.py" <command> ...`
- Other agents (Codex etc.): `python3 <this skill's folder>/scripts/insightpro.py <command> ...`

It needs outbound HTTPS to `https://insightpro-api.einsia.ai` (override with `--base` or
`INSIGHTPRO_API_BASE_URL`). If a request fails, report the error; never invent entries, ids or titles.

| Need | Command |
|---|---|
| Which domains are relevant | `domains "<question in plain words>"` (try technical phrasings too) |
| Entries close in meaning, inside a domain | `semantic "<description>" --domain <domain_id> [--kind insight\|problem]` |
| Exact terms, names, acronyms | `search "<terms>" [--domain <id>] [--kind ...] [--mode any]` |
| A domain's strongest entries | `entries <domain_id> --kind insight --sort paper_count` |
| One entry in full | `entry <entry_id> [--members 10]` |
| One paper | `paper <numeric id>` or `paper <arXiv id or arxiv.org URL>` |
| Several papers | `papers <id> <id> ...` (up to 50) |

Add `--json` for raw API output, `--width 0` for untruncated text, `--lang zh` for the Chinese originals.

## Search strategy

1. Semantic search across all 856 domains at once is imprecise. When the topic is not tied to a
   known domain, first run `domains` to find one or two domains, then use `semantic --domain` and
   `entries --sort paper_count` inside them.
2. Use lexical `search` for exact technical terms; it requires all words by default
   (`--mode any` relaxes this).
3. Before relying on an entry, open it with `entry` to see its scope, member evidence and the
   conditions under which it works or fails, then open the key supporting papers with `paper`/`papers`.

## How to report

- Cite entries by id with their supporting-paper counts; `paper_count` counts supporting papers in
  the library, not citations.
- Cite papers as `[paper_id] Full title` with the record link the client prints
  (`https://insightpro-api.einsia.ai/api/v1/papers/<id>`) and the arXiv link when present.
  Do not invent InsightPro ids for papers that are not in the library.
- Distinguish what an entry or paper record says from your own inference. Entries reflect the
  literature at collection time; recent work outside the library may have changed the picture,
  so suggest a web check when novelty or currency matters.
