---
name: team
description: "InsightPro: generate a chosen number of research ideas inside this conversation with parallel author subagents (N agents x M ideas each). Each author follows the InsightPro web protocol (InsightPro API plus required literature search) in its own folder; the results are validated and merged. Needs no separate CLI login and uses this session's model and quota. Use when the user asks for a number of ideas or agents to be run here, for example \"give me 10 ideas\" or \"5 agents, 2 ideas each\"."
argument-hint: "<agents> <ideas per agent> <research question>"
disable-model-invocation: true
allowed-tools: Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/multi.py" *), Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/insightpro.py" *)
---

# InsightPro team: N author subagents x M ideas each

Each author is a subagent of this conversation that runs a full InsightPro research round for M ideas in
its own folder. There is no discussion or selection stage: every validated idea is delivered. (For
discussion, revision and an independent Top-K selection, use the `multi` skill instead.)

`<skill folder>` is the folder containing this file (in Claude Code: `${CLAUDE_SKILL_DIR}`).

## 1. Settle the request with the user

1. **Question.** From the text given with this skill (in Claude Code: `$ARGUMENTS`); ask if missing.
2. **Agents and ideas.** Use the numbers the user gave. If they gave only a total K, propose a split and
   confirm it: prefer more agents with fewer ideas each, up to about 6 agents (more independent views,
   shorter runs), then raise the ideas per agent. Examples: 4 = 4x1, 6 = 6x1, 8 = 4x2, 10 = 5x2,
   12 = 6x2, 15 = 5x3, 20 = 5x4.
3. **Domain.** All authors share one InsightPro domain. Run
   `python3 <skill folder>/scripts/insightpro.py domains "<question>"` with the question and two technical
   rephrasings, open the best candidates with `insightpro.py domain <id>`, and pick the clear winner (ask
   the user if two are close).
4. **Cost and time.** Each author is a full research round (typically 20-60 minutes and many tool calls),
   and all of them run in this session's quota, so the total cost is roughly N times one `ideate` run.
   Say so and get a go-ahead.

## 2. Prepare the folders

```bash
python3 <skill folder>/scripts/multi.py team-prepare --question "<question>" --domain <domain_id> \
  --authors <N> --cards <M>
```

It prints JSON: the run folder (`./insightpro_runs/<date>-team-<slug>/`) and, for each author, a task file
and working folder. The task file holds the complete protocol for that author.

## 3. Spawn the authors, all at once

Give every author exactly this message, with its own task file: `Read your task file <task_file>
completely, then carry it out.` Start all N in the same step so they run in parallel, then wait for all of
them. Do not do the authors' research yourself, and do not pass one author's results to another.

- **Claude Code:** use the Agent tool with the subagent type `insightpro:author` (shipped with this plugin),
  one call per author, all in one message. Their results arrive as completion notifications.
- **Codex:** spawn one subagent per author with the message above (the default worker type is fine) and
  wait for all of them. Subagents inherit this session's sandbox, so network access must be enabled for
  this session (`-c sandbox_workspace_write.network_access=true`); otherwise every author fails at the
  first API call.

## 4. Collect, repair, report

1. `python3 <skill folder>/scripts/multi.py team-collect --run-dir <run folder>`
2. If it reports problems, send each author its problem text (continue that subagent if your environment
   can; otherwise start a new author agent with: `Your task file is <task_file>. A previous attempt left these
   problems in your working folder: <problems>. Fix the deliverables in place.`), then collect again. Stop
   after two repair rounds and tell the user which authors are still incomplete.
3. When it reports `ok`, read `<run folder>/SUMMARY.md` and `IDEAS.json` and report to the user in their
   language: every idea's title with its card id and author, any ideas from different authors that look
   like near-duplicates (say so; do not delete them), and the paths of `IDEAS.json`, `SUMMARY.md` and each
   author's `IDEA.md` / `SEARCH_LOG.md` under `authors/<author>/work/out/`.

Isolation note: authors work in separate folders and are told not to read each other's work, but subagents
share one filesystem, so this is not a sandboxed separation.
