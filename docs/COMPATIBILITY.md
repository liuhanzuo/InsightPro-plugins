# InsightPro Cross-Harness Compatibility Matrix (`v0.5.0`)

This document summarizes the packaging targets, host capabilities, single-agent vs. native multi-agent
integration mechanics, and verification status across all five supported agent harnesses.

## 1. Tested CLI Versions & Packaging Targets

| Harness | Tested CLI Version | Package Location | Manifest / Entry Point | Lifecycle Hook / Extension |
|---|---|---|---|---|
| **Antigravity (`agy`)** | `1.5.23` | `plugins/agy/insightpro` | Root `plugin.json` + `hooks.json` + `.agents/plugins.json` + `.antigravity-plugin/marketplace.json` | `PostToolUse` hook (`write_file\|edit_file`) + scoped `rules/AGENTS.md` |
| **OpenAI Codex (`codex`)** | `codex-cli 0.172.0` | `plugins/codex/insightpro` | `.codex-plugin/plugin.json` + `.agents/plugins/marketplace.json` | Explicit CLI validation (public plugins omit automatic hooks) |
| **Claude Code (`claude-code`)** | `2.1.335` | `plugins/claude-code/insightpro` | `.claude-plugin/plugin.json` + `.claude-plugin/marketplace.json` | `PostToolUse` hook (`Write\|Edit`, `${CLAUDE_PLUGIN_ROOT}`) |
| **DeepSeek Harness (`dsh`)** | `0.2.2-rc.5` | `plugins/dsh/insightpro` | `package.json` (`dsh-plugin-insightpro`, `dsh.manifestVersion: 1`, `dsh.bundle.patch`), `cordis.patch.yml`, `index.js`, `.dsh/plugin-market-index.json` | Zero-dep ESM Cordis `SkillProvider` (`rank: 600` default) |
| **Qoder (`qoder`)** | `qodercli 1.2.0` | `plugins/qoder/insightpro` | `.qoder-plugin/plugin.json` + `.qoder-plugin/marketplace.json` | `PostToolUse` hook (`Write\|Edit`, `${QODER_PLUGIN_ROOT}`) |

All five bundles ship Python 3.9+ stdlib Core (`insightpro_core/`, `schemas/`, `insightpro_cli.py`),
contain **zero** third-party Python/Node runtime dependencies, **zero** custom `agents/*.md` profiles,
and **zero** nested CLI orchestrators (`claude -p`, `codex exec`, etc.).

---

## 2. Single-Agent & Native Multi-Agent Capabilities

| Capability | AGY | Codex | Claude Code | DSH | Qoder |
|---|---|---|---|---|---|
| Direct Lookup without task creation | Verified live (`stats`, `HAS_TASKS=no`) | Verified live (`stats`, `HAS_TASKS=no`) | Verified via local non-packaged test bridge (`stats`, no task created) | Verified live (`stats`, no task created) | Contract & skill discovery verified (`qodercli 1.2.0`); `-p` inference awaiting Qoder login/BYOK |
| Single-session ideation (`init-task` -> `export`) | Verified live (`gemini-4-neon-xhigh`, `--mode strict_single`) | Verified live (`gpt-6.2-sol` `xhigh`, `network_access=true`) | Exercised end-to-end via local test bridge (awaiting live Anthropic run) | Verified live (`deepseek-flash` `max`, `--mode strict_single`) | Packaging, `PostToolUse` hook & skill contract verified; `-p` ideation awaiting Qoder login/BYOK |
| Native delegation / multi-agent | Verified live (`invoke_subagent` on `gemini-4-neon-xhigh` & AGY Orchestrator `gemini-pro-orchestrator-neon` native Plan→Execute handoff + `worker-brief`; also supports `/swarm`, `/teamwork`, `/boost`) | Verified live (`spawn_agent` sharing session sandbox on `gpt-6.2-sol` `xhigh` & `ultra` — 5 native threads) | Exercised end-to-end via local test bridge (`Agent` / `isolation: worktree`; Agent Teams) | Verified live (`subagent`, `subagent_fork`; also supports `workflow`, Team mode) | Built-in `Agent` (`general-purpose`, `Explore`, `Plan`) + `--worktree` via `worker-brief` (awaiting Qoder login/BYOK for live run) |
| Shared-write shard isolation (`--access shared-write`) | Verified live (`workspace: "inherit"` + shared `--task-dir`) | Verified live (shared sandbox + `--actor` shards) | Exercised via local bridge (`Agent` / shared path) | Verified live (shared workspace + `--actor` shards) | Documented & supported via `worker-brief --access shared-write` |
| Read-only / isolated worker handoff (`--access return-only`) | Verified live (`workspace: "branch"` via `self` for web/API; `research` for offline read-only critique) | Verified live (isolated `--actor` shards + `worker-brief --access return-only`) | Exercised via local bridge (`isolation: worktree`) | Verified live (`worker-brief --access return-only` + parent persistence) | Documented & supported for `Explore`/`Plan`/`--worktree` via `worker-brief --access return-only` |
| Automatic `PostToolUse` artifact check | Verified (`write_file` / `edit_file`) | N/A (explicit `validate`) | Verified (`Write` / `Edit`) | N/A (explicit `validate`) | Verified (`Write` / `Edit` hook wrapper + `qodercli plugins validate`) |

---

## 3. Install & Quick Verification Commands

- **AGY**:
  ```bash
  agy plugin install ./plugins/agy/insightpro
  agy plugin validate ./plugins/agy/insightpro --strict --json
  agy plugin validate ./.antigravity-plugin/dist/insightpro.zip --strict --json
  agy plugin validate ./.antigravity-plugin/marketplace.json --strict --json
  ```
- **Codex** (in repo checkout or directly from GitHub):
  ```bash
  codex plugin marketplace add .
  # Or directly from GitHub:
  # codex plugin marketplace add liuhanzuo/InsightPro-plugins
  codex plugin add insightpro@insightpro
  ```
- **Claude Code** (from GitHub or a local repo checkout):
  ```bash
  # Directly from GitHub:
  claude plugin marketplace add liuhanzuo/InsightPro-plugins
  # Or from a local repo checkout:
  # claude plugin marketplace add .
  claude plugin install insightpro@insightpro
  claude plugin validate ./plugins/claude-code/insightpro
  claude plugin validate .
  claude --plugin-dir ./plugins/claude-code/insightpro
  ```
- **DSH**:
  ```bash
  dsh plugin --profile tui add ./plugins/dsh/insightpro
  dsh --profile tui --dump-config
  # Or add remote Format 1 index URL in Discover (with experimental plugin-market bundle enabled):
  # https://raw.githubusercontent.com/liuhanzuo/InsightPro-plugins/main/.dsh/plugin-market-index.json
  ```
- **Qoder**:
  ```bash
  # Directly from GitHub:
  qodercli plugins marketplace add liuhanzuo/InsightPro-plugins
  # Or from a local repo checkout:
  # qodercli plugins marketplace add .
  qodercli plugins install insightpro@insightpro
  qodercli plugins validate ./plugins/qoder/insightpro --strict --json
  qodercli --plugin-dir ./plugins/qoder/insightpro
  ```

---

## 4. Verification Scope & Honest Simulation Boundaries

Verified on macOS (`darwin-arm64`) against built `plugins/` artifacts:

1. **Deterministic Packaging & Core Tests**: Offline unit tests covering Windows/POSIX locking portability, Draft 2020-12 schema validation, same-origin API redirects, public HTTPS source policy (aligned with `InsightPro/tools/web_search.py` for out-of-the-box VPN/TUN/proxy compatibility), `--no-log` strict disk isolation, per-observation sharded ledgers, version-bound certification, chronological review immutability, symlink-safe cleanup, and `PostToolUse` hook isolation (`python3 -m unittest discover -s tests -v`, plus live API/OpenAlex E2E on `test_knowledge.py` when `INSIGHTPRO_LIVE=1`).
2. **Official CLI Validators & Lifecycle Checks**:
   - `agy plugin validate ... --strict --json` (directory, `.antigravity-plugin/dist/insightpro.zip`, and remote `.antigravity-plugin/marketplace.json` archive checksum): passed (0 errors, 0 warnings).
   - `codex plugin marketplace add` / `plugin add` / `plugin list --json` / `plugin remove` (isolated `CODEX_HOME`): passed.
   - `claude plugin validate ./plugins/claude-code/insightpro` and `claude plugin validate .`: passed.
   - `dsh plugin --profile <name> add ...`, `dsh --profile <name> --dump-config`, Node ESM Cordis `SkillProvider` `apply`/`list`/`get`, and `@deepseek-ai/dsh-plugin-market-index` `parseMarketIndex` + `marketInstallTarget` on `.dsh/plugin-market-index.json`: passed.
   - `qodercli plugins validate ./plugins/qoder/insightpro --strict --json` (manifest `.qoder-plugin/plugin.json`, `0` errors, `0` warnings, `skills: [insightpro]`, `hooks: [PostToolUse Write|Edit command]`), isolated `--config-dir` `plugins marketplace add` / `install insightpro@insightpro` / `list --json` (confirming `.qoder-plugin/marketplace.json` precedence over `.claude-plugin/marketplace.json`) / `skills list --all` / `uninstall` / `marketplace remove`: passed on `qodercli 1.2.0`.
3. **End-to-End Single-Agent & Multi-Agent Ideation Matrix (`adaptive-compute-termination` domain)**:
   - **AGY (`1.5.23`, `gemini-4-neon-xhigh`)**, **Codex (`0.172.0`, `gpt-6.2-sol` `xhigh`)**, and **DSH (`0.2.2-rc.5`, official DeepSeek `deepseek-flash` `max`)**: Executed real end-to-end single-agent (`--mode strict_single`) and harness-native multi-agent (`--mode native_research`: `worker-brief` in both `shared-write` and `return-only`, multi-actor shards, `v001.json` -> `critique` -> `revision_response` -> `v002.json` -> `selection` -> `validate` -> `export`), passing **6/6 `verified`** (`0 errors`, `0 warnings`, `0 API/web failures`, and `0 EVIDENCE_WORK_MISMATCH`) against the aligned `web.py` and L2 validator (`5dc0b38`/`638dd29`), followed by full offline unit/integration suites and `agy plugin validate .antigravity-plugin/marketplace.json --strict --json`.
   - **Native Orchestrator & Ultra Modes**: Dedicated live runs on **AGY Orchestrator (`gemini-pro-orchestrator-neon`)** (native Plan→Execute handoff, `worker-brief`, 6 dispatched subagents across `explorer-library`/`explorer-frontier`/`novelty-auditor`/`critic-peer`/`reviser-author`/`selector-panel`, cleanly resumed across session turns) and **Codex `gpt-6.2-sol` (`model_reasoning_effort="ultra"`)** (single uninterrupted run spawning 5 native threads / 5 actor shards via `spawn_agent`/`wait_agent`) both completed full `v001 -> critique -> revision_response -> v002 -> selection -> validate -> export` (`ok=True`, `0 errors`; each honestly reported `partial` solely because 1 optional PDF lookup failed due to local `pdftotext` absence on macOS).
   - **Claude Code (`2.1.335`)**: Exercised headless through single-agent and multi-agent (`Agent` + `isolation: worktree`) flows via a non-packaged local test bridge backed by Codex `gpt-6.2-sol` (`xhigh`) in isolated `HOME` environments.

**Explicit Limitations**:
- Live Anthropic Claude model inference has **not** yet been exercised locally; Claude Code end-to-end runs reflect simulated model decisions through a non-packaged local test harness bridge, not official Anthropic servers.
- Live Qoder (`qodercli 1.2.0`) headless `-p` inference and BYOK local Codex simulation bridge runs have **not** yet been exercised locally because `qodercli -p` requires an authenticated Qoder account (`logged_in: false`, `Not logged in · Please run /login`, `allow_byok: 0`) rather than unauthenticated `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` environment variables. Qoder IDE and Qoder Desktop (whose `PostToolUse` hook contract documents `edit_file` and `feedback`) have also not yet been tested locally.
- Deterministic `validate` verifies structural schema and evidence bindings only and never certifies scientific novelty or correctness.
