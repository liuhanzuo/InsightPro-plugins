---
name: ideate
description: "InsightPro: run the InsightPro single-agent research protocol on a research question and deliver one fully developed, novelty-checked research idea (Top1) as IDEAS.json, IDEA.md and SEARCH_LOG.md. Combines the InsightPro AI-literature library (856 domains of distilled insights and problems) with three required rounds of public literature search. A long task (often 30 minutes or more, many tool calls) that writes files: run it only when the user explicitly asks for a research idea or invokes this skill."
argument-hint: "<research question>"
disable-model-invocation: true
allowed-tools: Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/web_search.py" *), Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/library_client.py" *), Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/insightpro.py" *), Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/check_deliverables.py" *)
---

# InsightPro ideation run

This skill runs the protocol InsightPro uses for single-agent idea generation (the web-search
version, draft v3 of 2026-11-28): find the domain from the user's question, explore its problems and
insights in the InsightPro library, check everything against the public literature at three points,
and deliver exactly one developed idea.

## Before starting

1. **Get the research question.** It is the text the user gave with this skill (in Claude Code:
   `$ARGUMENTS`). If it is empty or too vague to search, ask the user for it before doing anything else.
2. **Tell the user what will happen**: a long run (often 30+ minutes) with many web and API requests,
   writing files into one new folder. Proceed unless they object.
3. **Check network access.** Run `python3 <skill folder>/scripts/insightpro.py stats`. If it fails
   because the sandbox blocks the network (common in Codex's default sandbox), ask the user to allow
   network access for this task; the protocol cannot be done offline. Never fall back to memory or
   invented sources.
4. **Create the run folder** in the current directory: `insightpro_runs/<YYYY-MM-DD>-<short-slug>/`
   (slug: a few words of the question, lowercase, hyphens). This is `{run_dir}` below.

`<skill folder>` is the folder containing this file (in Claude Code: `${CLAUDE_SKILL_DIR}`). The bundled
scripts are `scripts/web_search.py` (arXiv, OpenAlex, Crossref, DataCite search, citing-paper lookup
and ranged reading of sources), `scripts/library_client.py` (InsightPro client used by the protocol),
`scripts/insightpro.py` (compact InsightPro client with semantic domain and entry search) and
`scripts/check_deliverables.py`. All use only the Python 3 standard library and public endpoints; no key.

## The run

5. **Read `references/research_prompt.md` in full** (about 170 lines; read all of it before acting).
   It is the task. Fill its placeholders as: `{current_date}` = today's date, `{user_question}` = the
   research question, `{run_dir}` = the run folder.
6. **Follow it step by step.** In particular:
   - Web search is required at three points (opening survey, cross-check after InsightPro, final
     search before finalising). If your environment has its own web search tool you may use it as
     well; log those queries in SEARCH_LOG.md too.
   - Run web_search.py as `INSIGHTPRO_READING_OUT={run_dir} python3 <skill folder>/scripts/web_search.py ...`.
   - The protocol is single-agent: do not delegate to subagents.
   - Semantic search across all domains at once is imprecise; after choosing domains, search inside
     them (`insightpro.py semantic "<description>" --domain <id>`, `entries <id> --kind problem --sort paper_count`).
   - Record failures and rate limits honestly; a search with no hits is not evidence of novelty.

## Finishing

7. Run `python3 <skill folder>/scripts/check_deliverables.py {run_dir}` and fix every problem it reports.
8. Report to the user, in their language: the idea's title; the core problem (with its InsightPro
   entry id); the mechanism and the insights it borrows; the closest prior work inside and outside
   the library; the novelty verdict and main unresolved risks; and the paths of IDEAS.json, IDEA.md
   and SEARCH_LOG.md. Be explicit about anything the run could not check.
