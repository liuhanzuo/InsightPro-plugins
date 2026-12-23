# InsightPro Cross-Harness Compatibility Matrix (`v0.9.0`)

This document summarizes the packaging targets, host capabilities, single-agent vs. native multi-agent
integration mechanics, and verification status across all eleven supported agent harnesses.

## 1. Tested CLI Versions & Packaging Targets

| Harness | Tested CLI Version | Package Location | Manifest / Entry Point | Lifecycle Hook / Extension |
|---|---|---|---|---|
| **Antigravity (`agy`)** | `1.5.23` | `plugins/agy/insightpro` | Root `plugin.json` + `hooks.json` + `.agents/plugins.json` + `.antigravity-plugin/marketplace.json` | `PostToolUse` hook (`write_file\|edit_file`) + scoped `rules/AGENTS.md` |
| **OpenAI Codex (`codex`)** | `codex-cli 0.172.0` | `plugins/codex/insightpro` | `.codex-plugin/plugin.json` + `.agents/plugins/marketplace.json` | Explicit CLI validation (public plugins omit automatic hooks) |
| **Claude Code (`claude-code`)** | `2.1.335` | `plugins/claude-code/insightpro` | `.claude-plugin/plugin.json` + `.claude-plugin/marketplace.json` | `PostToolUse` hook (`Write\|Edit`, `${CLAUDE_PLUGIN_ROOT}`) |
| **Cursor (`cursor`)** | `2026.12.15-99da7c2` (`agent`) | `plugins/cursor/insightpro` | `.cursor-plugin/plugin.json` + `.cursor-plugin/marketplace.json` + `rules/insightpro.mdc` | `afterFileEdit` hook (`${CURSOR_PLUGIN_ROOT}/hooks/validate_artifact.py`; also accepts `postToolUse` payload) |
| **OpenCode (`opencode`)** | `v2.6.7` | `plugins/opencode/insightpro` | `package.json` (`opencode-plugin-insightpro`, `@opencode/plugin` v2 peerDep) + `index.js` + `lib.js` | Zero-dep ESM `ctx.skill.transform` + fail-open `ctx.tool.hook("execute.after")` (`write`/`edit`/`patch`) |
| **DeepSeek Harness (`dsh`)** | `0.2.2-rc.5` | `plugins/dsh/insightpro` | `package.json` (`dsh-plugin-insightpro`, `dsh.manifestVersion: 1`, `dsh.bundle.patch`), `cordis.patch.yml`, `index.js`, `.dsh/plugin-market-index.json` | Zero-dep ESM Cordis `SkillProvider` (`rank: 600` default) |
| **Kimi Code (`kimi-code`)** | `2.11.0` | `plugins/kimi-code/insightpro` | `kimi.plugin.json` + `.kimi-code/marketplace.json` | `PostToolUse` hook (`Write\|Edit`, `./hooks/validate_artifact.py`; appends `updatedToolOutput` when untruncated `<2000` chars) |
| **ZCode (`zcode`)** | `0.18.4` (`zai-org/ZCode@82a618d4`) | `plugins/zcode/insightpro` | `.zcode-plugin/plugin.json` (`en`+`zh-CN` `description_i18n`) + `.zcode-plugin/marketplace.json` + EN/ZH README | Auto-discovered `hooks/hooks.json` `PostToolUse` `process` hook (`Edit\|Write\|MultiEdit`, `${ZCODE_PLUGIN_ROOT}`) |
| **Qoder (`qoder`)** | `qodercli 1.2.0` | `plugins/qoder/insightpro` | `.qoder-plugin/plugin.json` + `.qoder-plugin/marketplace.json` | `PostToolUse` hook (`Write\|Edit`, `${QODER_PLUGIN_ROOT}`) |
| **Pi (`pi`)** | `1.11.0` (`@earendil-works/pi-coding-agent`) | `plugins/pi/insightpro` | `package.json` (`pi-plugin-insightpro`, `pi.extensions`, `pi.skills`) + root `package.json` (`private: true`) | Zero-dep pure ESM `tool_result` extension (`extensions/insightpro.js`, preserves `structuredContent`) |
| **Infinity Code (`infinity`)** | `0.2.0` (`hydro-project/infinity@f0667f36`) | `plugins/infinity/insightpro` | `plugin.json` + `mcp_server.py` + `INFINITY.md` + `rap.example.json` | Zero-dep stdlib stdio MCP server (22 tools via `infinity-mcp-bridge`, incl. sandbox-safe `insightpro_read_task_artifact`) + steering |

All eleven bundles ship Python 3.9+ stdlib Core (`insightpro_core/`, `schemas/`, `insightpro_cli.py`),
contain **zero** third-party Python/Node runtime dependencies, **zero** custom `agents/*.md` profiles,
and **zero** nested CLI orchestrators (`claude -p`, `codex exec`, `agent -p`, `pi -p`, `infinity -H`, etc.).

---

## 2. Single-Agent & Native Multi-Agent Capabilities

| Capability | AGY | Codex | Claude Code | Cursor | OpenCode | DSH | Kimi Code | ZCode | Qoder | Pi | Infinity |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Direct Lookup without task creation | Verified live (`stats`, no task) | Verified live (`stats`, no task) | Verified via local test bridge | Contract & schema verified; `-p` pending login | Verified via local test bridge (`stats`, no task) | Verified live (`stats`, no task) | Verified via local test bridge (`stats`, no task) | Verified via local test bridge (`stats`, no task) | Contract & skill discovery verified; `-p` pending login | Verified via local test bridge (`stats`, no task) | Verified via local test bridge (`stats`, no task) |
| Single-session ideation (`init-task` -> `export`) | Verified live (`gemini-4-neon-xhigh`, `strict_single`) | Verified live (`gpt-6.2-sol` `xhigh`, `network_access=true`) | Exercised via local test bridge | Packaging, rule & hook verified; `-p` pending login | Verified via local test bridge (`verified`, `0` errors) | Verified live (`deepseek-flash` `max`, `strict_single`) | Verified via local test bridge (`verified`, `0` errors) | Verified via local test bridge (`verified`, `0` errors) | Packaging, hook & skill contract verified; `-p` pending login | Verified via local test bridge (`partial`, `0` errors) | Verified via local test bridge (`partial`, `0` errors) |
| Harness-native multi-agent | Verified live (`invoke_subagent` / Orchestrator) | Verified live (`spawn_agent`, 5 threads) | Exercised via local test bridge (`Agent` / worktree) | Built-in subagents (documented via `worker-brief`) | Verified via local test bridge (`subagent` ×5, `--strict-collaboration` pass) | Verified live (`subagent`, `subagent_fork`, Team mode) | Verified via local test bridge (`Agent` ×3, `--strict-collaboration` pass) | Verified via local test bridge (`Agent` ×4 + `SendMessage`, `--strict-collaboration` pass) | Built-in `Agent` + `--worktree` (documented) | N/A in core (no built-in sub-agent; community extensions like `pi-subagents` supported via `worker-brief`) | Verified via local test bridge (`spawn_thread(fresh_context=true)` ×4, `--strict-collaboration` pass; export verified post-timeout on same task dir) |
| Automatic validation hook / MCP | Verified live (`write_file`/`edit_file`) | N/A (explicit `validate`) | Verified (`Write`/`Edit`) | Verified offline (literal `hooks/hooks.json` `afterFileEdit` + `postToolUse` shapes; live hook firing pending login) | Verified live (`execute.after` on `ideas/` & `reviews/`) | N/A (explicit `validate`) | Verified live (`PostToolUse` + `updatedToolOutput` `<2000` chars) | Verified live (`PostToolUse` `process` + `additionalContext`) | Verified (`Write`/`Edit` + `qodercli plugins validate`) | Verified live (`tool_result` on `write`/`edit`, skips errors/unrelated JSON) | Explicit MCP (`insightpro_validate` + 21 other tools via `infinity-mcp-bridge`) |

---

## 3. Install & Quick Verification Commands

- **AGY**: `agy plugin install ./plugins/agy/insightpro` · `agy plugin validate .antigravity-plugin/marketplace.json --strict --json`
- **Codex**: `codex plugin marketplace add liuhanzuo/InsightPro-plugins` · `codex plugin add insightpro@insightpro`
- **Claude Code**: `claude plugin marketplace add liuhanzuo/InsightPro-plugins` · `claude plugin install insightpro@insightpro`
- **Cursor (`cursor` / `agent`)**: `agent --plugin-dir ./plugins/cursor/insightpro` · `agent plugin marketplace add https://github.com/liuhanzuo/InsightPro-plugins` (IDE: `/add-plugin` or `~/.cursor/plugins/local/insightpro/`)
- **OpenCode (v2)**: `opencode plugin add 'git+https://github.com/liuhanzuo/InsightPro-plugins.git#path:plugins/opencode/insightpro'` (or local `opencode.jsonc` `"plugins": ["./plugins/opencode/insightpro"]`)
- **DSH**: `dsh plugin --profile tui add ./plugins/dsh/insightpro` · remote index `.dsh/plugin-market-index.json`
- **Kimi Code**: `/plugins install https://github.com/liuhanzuo/InsightPro-plugins/tree/main/plugins/kimi-code/insightpro` · `/plugins marketplace https://raw.githubusercontent.com/liuhanzuo/InsightPro-plugins/main/.kimi-code/marketplace.json`
- **ZCode**: `zcode plugins marketplace add /abs/path/to/InsightPro-plugins --scope user` · `zcode plugins install insightpro@insightpro --scope user` · `zcode plugins validate ./plugins/zcode/insightpro --json`
- **Qoder**: `qodercli plugins marketplace add liuhanzuo/InsightPro-plugins` · `qodercli plugins install insightpro@insightpro` · `qodercli plugins validate ./plugins/qoder/insightpro --strict --json`
- **Pi**: `pi install git:github.com/liuhanzuo/InsightPro-plugins` · `pi install ./plugins/pi/insightpro` · `pi list`
- **Infinity Code**: Merge `plugins/infinity/insightpro/rap.example.json` into `~/.infinity/rap.json` (or `.infinity/rap.json`) + expose `INFINITY.md` (and optional `.claude/skills/insightpro/`) to `rap-steering-server`

---

## 4. Verification Scope & Honest Simulation Boundaries

Verified on macOS (`darwin-arm64`) against built `plugins/` artifacts:

1. **Deterministic Packaging, Hooks, MCP & Core Tests**: Full offline suite (`python3 scripts/build.py --check && python3 -m unittest discover -s tests -v`), covering all 11 harness bundles, exact `harness=<name>` User-Agent tagging, Draft 2020-12 schemas, strict `cursor/plugins` manifest/marketplace schema checks, symlink-safe isolation, `PostToolUse` / `afterFileEdit` / `execute.after` / `tool_result` hook wrappers, OpenCode & Pi Node ESM contract checks, and Infinity `mcp_server.py` stdio JSON-RPC 2.0 + `insightpro_read_task_artifact` traversal/symlink guards.
2. **Official CLI Validators & Live Loading Checks**:
   - `agy plugin validate ... --strict --json`: verified locally against `.antigravity-plugin/dist/insightpro.zip`; GitHub Release `v0.9.0` validated upon publish.
   - `zcode plugins validate plugins/zcode/insightpro --json` (`0.18.4`): `{"ok": true, "diagnostics": []}`.
   - Cursor CLI `agent` (`2026.12.15-99da7c2`): isolated binary inspected (`--plugin-dir`, `plugin marketplace add`), `plugins/cursor/insightpro/.cursor-plugin/plugin.json` and `.cursor-plugin/marketplace.json` verified against `cursor/plugins` JSON schemas (`additionalProperties: false`).
   - `opencode v2.6.7`, `kimi 2.11.0`, `pi 1.11.0` (`pi install` + `pi list` on both `plugins/pi/insightpro` and repo root `package.json`), and `infinity-agent-cli 0.2.0` (`infinity-mcp-bridge` + `rap-steering-server` + `sandbox-local`): live loading confirmed on isolated homes.
3. **End-to-End Model Runs**:
   - **Native Vendor Backends**: AGY (`gemini-4-neon-xhigh` & Orchestrator), Codex (`gpt-6.2-sol` `xhigh` & `ultra`), and DSH (`deepseek-flash` `max`).
   - **Local Non-Packaged Codex GPT Simulation Bridge** (explicitly disclosed; test-only bridge kept out of git and `plugins/`):
     - **Claude Code (`2.1.335`)**: lookup, `strict_single`, `Agent` / worktree.
     - **OpenCode (`v2.6.7`)**: `lookup`, `strict_single` (`verified`, live `execute.after` hook), `native_research` (5 built-in `subagent` calls across 2 resumed segments due to 900s per-run timeout, `verified`, `--strict-collaboration` pass, live `execute.after` hook on `reviews/`).
     - **Kimi Code (`2.11.0`)**: `lookup`, `strict_single` (`verified`, live `PostToolUse` + `updatedToolOutput`), `native_research` (3 built-in `Agent` calls, `--min-fetched-works 3 --strict-collaboration` pass, `partial` due to 2 honest upstream arXiv `404` API lookups).
     - **ZCode (`0.18.4 @ 82a618d4`)**: `lookup`, `strict_single` (`verified`), isolated live `PostToolUse` `process` hook probe (`additionalContext` + `validation/hook-latest.json`), `native_research` (4 built-in `Agent` calls + 1 `SendMessage`, `--strict-collaboration` pass, `partial` due to 1 upstream Semantic Scholar download failure).
     - **Pi (`1.11.0`)**: `lookup`, `strict_single` (`partial` due to 1 upstream web failure, 3 arXiv HTML papers bound), isolated live `tool_result` extension hook probe on `write`/`edit` (plus clean skip on `isError: true` and unrelated JSON). `native_research` is N/A in Pi core.
     - **Infinity Code (`0.2.0 @ f0667f36`)**: `lookup`, `strict_single` (`partial`, `0` errors), `native_research` (4 built-in `spawn_thread(fresh_context=true)` child threads, all closed cleanly, live `validate --require-web-crosscheck` passed with `collaboration_coverage.complete: true`; driver hit 1500s timeout 1s after `validate`, and `export` + `--strict-collaboration` passed immediately afterward on the untouched task dir).

**Explicit Limitations**:
- Live vendor cloud inference for Anthropic Claude, OpenCode, Kimi Code, ZCode, Pi, and Infinity — as well as Cursor CLI (`agent -p`, requires `agent login` / `CURSOR_API_KEY`; no custom OpenAI base URL override in CLI) and Qoder (`qodercli -p`, requires login) — has **not** yet been exercised on this machine.
- In `infinity-agent-cli 0.2.0`, `infinity acp` emits `end_turn` prematurely between async tool rounds (`acp_server.rs`), so headless verification used the native daemon Unix-socket protocol. Also `insightpro_read_task_artifact` was added to `mcp_server.py` post-E2E after confirming per-thread `sandbox-local` worktrees cannot read uncommitted parent task files via `read_file`.
- Deterministic `validate` verifies structural schema and evidence bindings only and never certifies scientific novelty or correctness.
