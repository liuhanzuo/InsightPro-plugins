# Porting InsightPro Multi to the plugin (design notes)

Status: option A is implemented as the `multi` skill (`skills/multi/scripts/multi.py`, plugin 0.2.0, 2026-12-03); all stages use the web version. It also has `--mode parallel` (generate only, all cards kept) and `--top K`. A subagent variant without discussion is the `team` skill (`team-prepare` / `team-collect` plus the `insightpro:author` subagent in Claude Code, built-in subagents in Codex).

## 1. What InsightPro Multi does today

Source: `system/multi-api/` and `system/runtime/multi.py` in Einsia/InsightPro (main `4dd7907`).

| Stage | Who | Reads | Writes | Prompt |
|---|---|---|---|---|
| 1. Generate | 6 authors, each a fresh isolated single-agent session, in parallel | InsightPro API (+ optional web) | 5 complete idea cards each (30 in total) | `generation.md` (17k chars) |
| barrier | runtime | — | freezes the 30-card pool `generation.json` (read-only to everyone) | — |
| 2. Discuss | the same 6 sessions, resumed | the frozen pool | `DISCUSSION.json`: feedback on every other author's cards (exactly 5 peers) | `discuss.md` |
| barrier | runtime | — | freezes `discussions.json` | — |
| 3. Respond | the same 6 sessions, resumed | pool + all discussions | `FINAL.json`: a response to each of the 5 critics, and retain / revise / withdraw for each own card | `respond.md` |
| barrier | runtime | — | freezes `responses.json` and `final_pool.json` (active cards) | — |
| 4. Select | 1 selector, a new session that must not be an author session | final pool, discussions, responses | `TOP5.json`; rank 1 is the selector Top1, fixed before any judging | `select.md` |
| (5. Blueprint) | separate stage for selected cards | | | `blueprint.md` |

Mechanics worth keeping:
- **Session continuity**: an author's discuss and respond turns resume the native session that generated
  its cards (the runtime checks the session id never changes).
- **Hard barriers with validators**: a stage completes only when all six outputs validate (for example,
  each discussion covers exactly the five peers and only cites that peer's cards; each response decides
  exactly the author's own five card ids).
- **Isolation**: authors cannot see each other's work before the frozen pool; frozen files are
  bind-mounted read-only (bubblewrap); no sub-agents inside any session.
- **Independent selector**: a fresh session, checked not to reuse an author session.
- Parallelism 6 (`ThreadPoolExecutor(max_workers=6)`), one native turn may take up to 4 hours.

## 2. Claude Code mechanisms (official docs, checked 2026-12-03)

| Mechanism | Fits Multi? | Notes |
|---|---|---|
| Plugin subagents (`agents/*.md`) | as the author / selector roles | id `insightpro:<name>`; frontmatter `tools`, `disallowedTools`, `model`, `effort`, `maxTurns`, `skills`, `isolation: worktree`. Plugin agents ignore `permissionMode`, `hooks`, `mcpServers`. Start with an empty context (no parent history); only the final message returns. Remove `Agent` and `SendMessage` from authors so they cannot spawn helpers or message peers. |
| Main agent spawning subagents (`Agent` tool) | weak | ≥20 concurrent by default, nesting depth 3; but barriers depend on the model following instructions, and authors cannot be "resumed" across stages in a portable way. |
| **Dynamic workflows** (`workflows/*.js` in a plugin, `/insightpro:<name>`) | **best fit** | `parallel()` for the 6 authors, sequential `await` = hard barrier, `agent()` per role, resumable from cache after edits, up to 16 concurrent agents and 1000 `agent()` calls per run. The script itself has no filesystem access (agents do the file I/O). Needs a paid plan / API; in `-p` needs a `Workflow(...)` allow rule. |
| External orchestrator (`claude -p`) | faithful | one process per author turn: `--session-id` / `--resume` give true session continuity like the current Codex runtime; `--output-format json` returns `session_id` and cost; `--max-budget-usd`; `--plugin-dir`. Set `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0` and a long `BASH_DEFAULT_TIMEOUT_MS` for hour-long turns; pre-approve tools (`--allowedTools` / `--permission-mode`). Requires a logged-in CLI. |
| Agent teams | no | experimental (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`), interactive only, not in `-p` or the SDK. |
| Skills with `context: fork` | for single stages only | shortcut for "spawn one subagent with this skill as prompt". |

Isolation caveat: none of these is a filesystem sandbox (`isolation: worktree` only separates git
worktrees). Author isolation would rest on per-author output folders plus prompt rules, unlike the
bubblewrap read-only mounts of the current runtime.

## 3. Codex mechanisms (official docs + local codex-cli 0.169.1, checked 2026-12-03)

| Mechanism | Fits Multi? | Notes |
|---|---|---|
| Built-in subagents (`spawn_agent` / `wait_agent` …) | weak | On by default, parallel, summaries return to the parent. But "all agents share the same workspace, filesystem, and tool state" (no author isolation), subagents inherit the parent's sandbox and network, and the tool API is in flux (`multi_agent` v1 marked deprecated locally, `multi_agent_v2` off by default). |
| Agents shipped in a plugin | not possible | Codex plugins can bundle skills, MCP servers, apps, hooks and scripts, not agent definitions (openai/codex#18988 still open). |
| **`codex exec` per author** | **faithful** | `--json` gives `thread_id`; `codex exec resume <thread_id>` continues the same session (true session continuity, like the current runtime); `-C` per author folder; `-s workspace-write -c sandbox_workspace_write.network_access=true`; `-c web_search="live"`. Permission profiles with `filesystem.<path> = "deny"` can block reads of other authors' folders (sandbox-level isolation; needs testing here). Use a separate `CODEX_SQLITE_HOME` (or `--ephemeral`) per parallel job on shared storage. |
| Codex SDK (TS `@openai/codex-sdk`, Python `openai-codex`) | faithful | thread start / run / resume over `codex exec` or the app-server; needs an extra package. |
| `codex mcp-server` + Agents SDK | gone | removed from Codex; the cookbook using it is archived. |
| Hooks (`SubagentStop`, `Stop` with `decision:"block"`, `PreToolUse`) | guardrails only | plugin-shipped hooks only for manual desktop installs and not allowed in the public plugin directory. |

## 4. Recommendation

**A. One portable orchestrator for both agents (recommended first).** A `multi` skill that starts a
bundled Python orchestrator (standard library only) in the background. The orchestrator re-implements
`runtime/multi.py` with a pluggable engine, `claude -p` or `codex exec`:

1. Pick the domain once for all authors from the user's question (`insightpro.py domains`), or take
   a domain id from the user, so the 30 cards share one domain as in the paper.
2. Generate: N authors (default 6 × 5 cards) in parallel, each a fresh session started with a known
   session id (`claude -p --session-id` / `codex exec --json` → `thread_id`), each in its own private
   working folder outside the run folder (random path; Codex can additionally deny reads of sibling
   folders). Validate 5 cards per author; then freeze `generation.json`.
3. Discuss and respond: resume each author's own session (`--resume` / `exec resume`) with the
   existing `discuss.md` / `respond.md`, validate with the existing rules, freeze between stages.
4. Select: a fresh selector session with `select.md` writes `TOP5.json`; rank 1 = Top1.
5. Write `IDEAS.json` (Top5), the pool, discussions and responses into `insightpro_runs/<date>-multi-<slug>/`.

Why: hard barriers and validators in code, true session continuity, an independent selector, the
paper's prompts unchanged, one implementation for both Claude Code and Codex, resumable from the
per-stage state file. Costs: needs a logged-in CLI (`claude` or `codex`) on the machine, and a full
run is roughly N + 1 long agent sessions (hours, many times the cost of one `ideate` run), so it should
expose `--authors`, `--cards` and a budget (`claude --max-budget-usd`; Codex has no budget flag, use timeouts).

**B. Claude Code workflow (optional, Claude only).** `workflows/multi.js` in the plugin gives the best
in-app experience (parallel authors, `await` barriers, `/workflows` progress, resume from cache), but each
`agent()` call is a fresh agent, so discuss / respond must be given the author's own cards instead of
resuming its session, and workflows depend on the user's plan and a `Workflow(...)` permission.

**Not recommended:** relying on the main agent to sequence subagents by prompt (no hard barriers),
Claude agent teams (experimental, interactive only), or Codex built-in subagents (shared filesystem,
unstable API).

Open points to test before building A:
- nested runs: starting `codex exec` / `claude -p` from inside a Codex or Claude session (sandbox, network);
- Codex deny-read profiles under this machine's bubblewrap;
- whether a multi-hour `codex exec` / `claude -p` turn hits a timeout (set
  `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0` and a long `BASH_DEFAULT_TIMEOUT_MS` for Claude);
- which prompt set to use: `system/multi-api` (API, web optional) as in the paper, or a web-search variant like `ideate`.

Sources: Claude Code docs (sub-agents, plugins/components, skills, agent-teams, headless, agent-sdk/subagents,
workflows, costs at code.claude.com/docs/en/…); Codex docs (learn.chatgpt.com/docs/agent-configuration/subagents,
config-file/config-reference, non-interactive-mode, codex-sdk, mcp-server, hooks, environments/network-file-systems,
developers.openai.com/plugins/build/plugins); openai/codex issues #18988 and #28491.
