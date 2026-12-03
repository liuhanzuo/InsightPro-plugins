---
name: multi
description: "InsightPro: run the InsightPro multi-author research protocol (web version) on a research question. Several independent author sessions each develop idea cards in one InsightPro domain with required web literature search, then discuss each other's cards, revise or withdraw their own, and an independent selector session ranks a Top5. Runs in the background for hours and costs roughly (authors + 1) long agent sessions; use only when the user explicitly asks for a multi-agent / multi-author run."
argument-hint: "<research question>"
disable-model-invocation: true
allowed-tools: Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/multi.py" *), Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/insightpro.py" *)
---

# InsightPro Multi (web version)

This skill drives `scripts/multi.py`, a re-implementation of the InsightPro multi-author runtime:

1. **generate**: N authors (default 6), each a fresh agent session in its own folder, write M idea cards
   (default 5) for the same domain, following the web-search protocol (three required search points).
2. **discuss**: each author's own session is resumed and gives feedback on every other author's cards.
3. **respond**: the same sessions answer every critic and retain, revise or withdraw each of their cards.
4. **select**: a fresh selector session (never an author session) ranks a Top-K (default Top5); rank 1 is the Top1.

Barriers between stages are enforced in code: a stage finishes only when every output validates, and
earlier outputs are frozen read-only. Invalid outputs are sent back to the same session (up to three
attempts). The orchestrator calls the agent CLI itself (`claude -p` or `codex exec`), one process per turn.

`<skill folder>` below is the folder containing this file (in Claude Code: `${CLAUDE_SKILL_DIR}`).

## 1. Prepare (in this conversation)

1. **Question.** The research question is the text given with this skill (in Claude Code: `$ARGUMENTS`).
   Ask for it if it is missing.
2. **Domain.** All authors share one InsightPro domain. Run
   `python3 <skill folder>/scripts/insightpro.py domains "<question>"` with the question and with two
   technical rephrasings; open the best candidates with `insightpro.py domain <id>`. If one domain is
   clearly best, use it; if two are close, ask the user to choose.
3. **Settings and cost.** Tell the user what will run and get an explicit go-ahead before starting:
   - default 6 authors × 5 cards (30 cards) plus a selector, i.e. about 7 long agent sessions, often
     several hours in total and many times the cost of one `ideate` run;
   - a cheaper trial is `--authors 3 --cards 2` (the selector needs at least as many cards as `--top`);
   - `--top K` sets how many cards the selector ranks (default 5); for example 10 ideas after discussion:
     `--authors 5 --cards 4 --top 10`;
   - `--mode parallel` skips discussion and selection and delivers all N x M cards (for example 10 ideas:
     `--authors 5 --cards 2 --mode parallel`); a single author is allowed in this mode. To run N authors as
     subagents of this conversation instead of background CLI processes, use the `team` skill;
   - optional `--model`, `--effort`, and for Claude `--max-budget-usd` (per agent turn).
4. **Engine.**
   - In Claude Code use `--engine claude`. It needs the `claude` CLI on PATH and logged in (if the CLI
     lives elsewhere, pass `--bin <path>`). Author sessions run with these tools pre-approved: Bash,
     Read, Write, Edit, Glob, Grep, WebSearch, WebFetch, TodoWrite. Subagent tools are denied.
     Settings that belong to the current Claude Code session (desktop-app host variables, its gateway)
     are not passed to the authors. To use an API key or a gateway instead of the CLI login, pass
     `--env ANTHROPIC_BASE_URL=<url> --secret-env ANTHROPIC_API_KEY=<file holding the key>`
     (only the file path is stored; never put a key on the command line) and usually
     `--isolate-claude-config` so the authors do not load the user's hooks and plugins. If the gateway
     lacks the small model, also pass `--env ANTHROPIC_DEFAULT_HAIKU_MODEL=<main model>
     --env ANTHROPIC_SMALL_FAST_MODEL=<main model>`.
   - In Codex use `--engine codex`. Each author turn runs `codex exec` with `workspace-write`, network
     access and live web search. Starting it from inside Codex's own sandbox usually fails (the child
     needs network and must write `~/.codex`), so either run this step with full access approved, or
     give the user the start command to run in a normal terminal.

## 2. Start in the background

```bash
python3 <skill folder>/scripts/multi.py start --question "<question>" --domain <domain_id> \
  --engine claude|codex [--authors 6 --cards 5] --detach
```

It prints the run folder (`./insightpro_runs/<date>-multi-<slug>/`) and returns immediately. Tell the user
the folder and how to check progress. Do not watch it in a tight loop: check when the user asks, or at
long intervals.

## 3. Check, recover, report

- Progress: `python3 <skill folder>/scripts/multi.py status --run-dir <run folder>` (per-stage and
  per-author state; logs in `<run folder>/logs/`).
- If the status is `needs_attention`, read the error (agent CLI not logged in, network blocked, an author
  still producing invalid output after three attempts...). Fix the cause, then
  `python3 <skill folder>/scripts/multi.py resume --run-dir <run folder> --detach`. Finished turns are kept.
- To see what a stage sends: `multi.py prompt --run-dir <run folder> --phase discuss --author author-02`.
- When the status is `completed`, read `<run folder>/SUMMARY.md` and `IDEAS.json` (multi mode: the Top-K cards
  in rank order, each with the selector's reason; parallel mode: all cards) and report to the user in their
  language: the selected (or all) titles with
  card ids and authors, the Top1 and why it was chosen, how many cards were revised or withdrawn, and the
  paths of `IDEAS.json`, `SUMMARY.md`, and each author's `IDEA.md` / `SEARCH_LOG.md` under
  `authors/<author>/work/out/`.

Isolation note: authors work in separate folders and are told not to read each other's work, but there
is no filesystem sandbox between them (unlike the paper's runtime). Say so if the user needs a strict
replication.
