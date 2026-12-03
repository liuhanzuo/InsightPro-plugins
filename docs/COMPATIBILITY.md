# InsightPro Cross-Harness Compatibility Matrix (`v0.3.0`)

This document summarizes the packaging targets, host capabilities, single-agent vs. native multi-agent
integration mechanics, and verification status across all four supported agent harnesses.

## 1. Tested CLI Versions & Packaging Targets

| Harness | Tested CLI Version | Package Location | Manifest / Entry Point | Lifecycle Hook / Extension |
|---|---|---|---|---|
| **Antigravity (`agy`)** | `1.5.23` | `plugins/agy/insightpro` | Root `plugin.json` + `hooks.json` + `.agents/plugins.json` + `.antigravity-plugin/marketplace.json` | `PostToolUse` hook (`write_file\|edit_file`) + scoped `rules/AGENTS.md` |
| **OpenAI Codex (`codex`)** | `codex-cli 0.172.0` | `plugins/codex/insightpro` | `.codex-plugin/plugin.json` + `.agents/plugins/marketplace.json` | Explicit CLI validation (public plugins omit automatic hooks) |
| **Claude Code (`claude-code`)** | `2.1.335` | `plugins/claude-code/insightpro` | `.claude-plugin/plugin.json` + `.claude-plugin/marketplace.json` | `PostToolUse` hook (`Write\|Edit`, `${CLAUDE_PLUGIN_ROOT}`) |
| **DeepSeek Harness (`dsh`)** | `0.2.2-rc.5` | `plugins/dsh/insightpro` | `package.json` (`dsh-plugin-insightpro`, `dsh.manifestVersion: 1`, `dsh.bundle.patch`), `cordis.patch.yml`, `index.js`, `.dsh/plugin-market-index.json` | Zero-dep ESM Cordis `SkillProvider` (`rank: 600` default) |

All four bundles ship Python 3.9+ stdlib Core (`insightpro_core/`, `schemas/`, `insightpro_cli.py`),
contain **zero** third-party Python/Node runtime dependencies, **zero** custom `agents/*.md` profiles,
and **zero** nested CLI orchestrators (`claude -p`, `codex exec`, etc.).

---

## 2. Single-Agent & Native Multi-Agent Capabilities

| Capability | AGY | Codex | Claude Code | DSH |
|---|---|---|---|---|
| Direct Lookup without task creation | Verified live (`stats`, `HAS_TASKS=no`) | Verified live (`stats`, `HAS_TASKS=no`) | Verified via Codex-GPT bridge (`stats`, no task created) | Verified via Codex-GPT bridge (`stats`, no task created) |
| Single-session ideation (`init-task` -> `export`) | Supported | Supported (requires network enabled in sandbox) | Supported | Supported |
| Native delegation / multi-agent | `/swarm`, `/teamwork`, `/boost`, `invoke_subagent` | `spawn_agent` sharing session sandbox | `Agent` subagents / Agent Teams | `subagent`, `workflow`, Team mode (`team_task_*`) |
| Shared-write shard isolation (`--access shared-write`) | `workspace: "inherit"` + shared `--task-dir` | Shared sandbox + `--actor` shards | Standard `Agent` / shared path | Shared workspace + `--actor` shards |
| Read-only / isolated worker handoff (`--access return-only`) | Supported (e.g., `research` / read-only explorers) | Supported (read-only sandbox children) | Supported (restricted `isolation: worktree`) | Supported (restricted workers) |
| Automatic `PostToolUse` artifact check | Verified (`write_file` / `edit_file`) | N/A (explicit `validate`) | Verified (`Write` / `Edit`) | N/A (explicit `validate`) |

---

## 3. Install & Quick Verification Commands

- **AGY**:
  ```bash
  agy plugin validate ./plugins/agy/insightpro --strict --json
  agy plugin validate ./.antigravity-plugin/dist/insightpro.zip --strict --json
  agy plugin validate ./.antigravity-plugin/marketplace.json --strict --json
  ```
- **Codex** (in repo checkout or isolated `CODEX_HOME`):
  ```bash
  codex plugin marketplace add .
  codex plugin add insightpro@insightpro
  ```
- **Claude Code**:
  ```bash
  claude plugin validate ./plugins/claude-code/insightpro
  claude plugin validate .
  claude --plugin-dir ./plugins/claude-code/insightpro
  ```
- **DSH**:
  ```bash
  dsh plugin --profile tui add ./plugins/dsh/insightpro
  dsh --profile tui --dump-config
  # Or add remote Format 1 index URL in Discover (with experimental plugin-market bundle enabled):
  # https://raw.githubusercontent.com/liuhanzuo/InsightPro-plugins/lchen/.dsh/plugin-market-index.json
  ```

---

## 4. Verification Scope & Honest Simulation Boundaries

Verified on macOS (`darwin-arm64`) against built `plugins/` artifacts:

1. **Deterministic Packaging & Security/Core Tests**: Offline unit tests covering Windows/POSIX locking portability, Draft 2020-12 schema validation, same-origin API + global-IP web redirect guards, per-observation sharded ledgers, version-bound certification, chronological review immutability, symlink-safe cleanup, and PostToolUse hook isolation (`unittest` suite + live API/OpenAlex E2E when `INSIGHTPRO_LIVE=1`).
2. **Official CLI Validators & Lifecycle Checks**:
   - `agy plugin validate ... --strict --json` (directory & `.antigravity-plugin/dist/insightpro.zip`): passed (0 errors, 0 warnings), plus remote archive checksum check via `.antigravity-plugin/marketplace.json`.
   - `codex plugin marketplace add` / `plugin add` / `plugin list --json` / `plugin remove` (isolated `CODEX_HOME`): passed.
   - `claude plugin validate ./plugins/claude-code/insightpro` and `claude plugin validate .`: passed.
   - `dsh plugin --profile <name> add ...`, `dsh --profile <name> --dump-config`, Node ESM Cordis `SkillProvider` `apply`/`list`/`get`, and `@deepseek-ai/dsh-plugin-market-index` `parseMarketIndex` + `marketInstallTarget` on `.dsh/plugin-market-index.json`: passed.
3. **End-to-End Agent Session Smoke Tests**:
   - **AGY (`1.5.23`)**: Live `agy --model gemini-4-hydrogen-low` Direct Lookup (`stats` -> `856` domains) plus unrelated file edit under the live `PostToolUse` hook passed in an isolated workspace.
   - **Codex (`0.172.0`)**: Live `codex exec` (`gpt-6.2-sol`, `sandbox workspace-write` with `network_access=true`) Direct Lookup (`stats` -> `856` domains) passed in an isolated workspace; multi-agent `spawn_agent` worker handoff (`worker-brief`) was exercised earlier in development prior to final Core hardening.
   - **Claude Code (`2.1.335`) & DSH (`0.2.2-rc.5`)**: Because neither Anthropic API keys nor DeepSeek API keys are configured locally, end-to-end headless Direct Lookup tests (`INSIGHTPRO_SIM_HARNESS=1`) routed Anthropic Messages (`ANTHROPIC_BASE_URL`) and OpenAI Chat (`dsh-llm-pi-ai` `openai-completions`) through `tests/helpers/sim_codex_bridge.py` backed by local Codex GPT. Both CLIs discovered the `insightpro` skill, invoked `insightpro_cli.py stats`, and returned the live `856` domain count cleanly in isolated `HOME` / `DSH_HOME` environments.

**Explicit Limitations**:
- Live Anthropic Claude and live DeepSeek model inference were **not** exercised locally; Claude Code and DSH end-to-end runs reflect simulated model decisions via `tests/helpers/sim_codex_bridge.py`.
- Full multi-turn Ideation -> multi-agent Critique -> Revise -> Select workflows under real restricted child sandboxes (e.g., `/teamwork` read-only explorers or Claude `isolation: worktree`) have unit coverage for `worker-brief --access return-only` and parent persistence, while full multi-round live sessions on Claude Code and DSH await environments with live Anthropic/DeepSeek credentials.
- Deterministic `validate` verifies structural schema and evidence bindings only and never certifies scientific novelty or correctness.
