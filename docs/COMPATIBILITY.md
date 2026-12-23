# InsightPro Cross-Harness Compatibility Matrix (`v0.7.0`)

This document summarizes the packaging targets, host capabilities, single-agent vs. native multi-agent
integration mechanics, and verification status across all eight supported agent harnesses.

## 1. Tested CLI Versions & Packaging Targets

| Harness | Tested CLI Version | Package Location | Manifest / Entry Point | Lifecycle Hook / Extension |
|---|---|---|---|---|
| **Antigravity (`agy`)** | `1.5.23` | `plugins/agy/insightpro` | Root `plugin.json` + `hooks.json` + `.agents/plugins.json` + `.antigravity-plugin/marketplace.json` | `PostToolUse` hook (`write_file\|edit_file`) + scoped `rules/AGENTS.md` |
| **OpenAI Codex (`codex`)** | `codex-cli 0.172.0` | `plugins/codex/insightpro` | `.codex-plugin/plugin.json` + `.agents/plugins/marketplace.json` | Explicit CLI validation (public plugins omit automatic hooks) |
| **Claude Code (`claude-code`)** | `2.1.335` | `plugins/claude-code/insightpro` | `.claude-plugin/plugin.json` + `.claude-plugin/marketplace.json` | `PostToolUse` hook (`Write\|Edit`, `${CLAUDE_PLUGIN_ROOT}`) |
| **OpenCode (`opencode`)** | `v2.6.7` | `plugins/opencode/insightpro` | `package.json` (`opencode-plugin-insightpro`, `@opencode/plugin` v2 peerDep) + `index.js` + `lib.js` | Zero-dep ESM `ctx.skill.transform` + fail-open `ctx.tool.hook("execute.after")` (`write`/`edit`/`patch`) |
| **DeepSeek Harness (`dsh`)** | `0.2.2-rc.5` | `plugins/dsh/insightpro` | `package.json` (`dsh-plugin-insightpro`, `dsh.manifestVersion: 1`, `dsh.bundle.patch`), `cordis.patch.yml`, `index.js`, `.dsh/plugin-market-index.json` | Zero-dep ESM Cordis `SkillProvider` (`rank: 600` default) |
| **Kimi Code (`kimi-code`)** | `2.11.0` | `plugins/kimi-code/insightpro` | `kimi.plugin.json` + `.kimi-code/marketplace.json` | `PostToolUse` hook (`Write\|Edit`, `./hooks/validate_artifact.py`; appends `updatedToolOutput` when untruncated `<2000` chars) |
| **ZCode (`zcode`)** | Spec-validated (`zai-org/zcode-plugins` contract) | `plugins/zcode/insightpro` | `.zcode-plugin/plugin.json` (`en`+`zh-CN` `description_i18n`) + `.zcode-plugin/marketplace.json` + EN/ZH README | Auto-discovered `hooks/hooks.json` `PostToolUse` `process` hook (`Edit\|Write\|MultiEdit`, `${ZCODE_PLUGIN_ROOT}`) |
| **Qoder (`qoder`)** | `qodercli 1.2.0` | `plugins/qoder/insightpro` | `.qoder-plugin/plugin.json` + `.qoder-plugin/marketplace.json` | `PostToolUse` hook (`Write\|Edit`, `${QODER_PLUGIN_ROOT}`) |

All eight bundles ship Python 3.9+ stdlib Core (`insightpro_core/`, `schemas/`, `insightpro_cli.py`),
contain **zero** third-party Python/Node runtime dependencies, **zero** custom `agents/*.md` profiles,
and **zero** nested CLI orchestrators (`claude -p`, `codex exec`, etc.).

---

## 2. Single-Agent & Native Multi-Agent Capabilities

| Capability | AGY | Codex | Claude Code | OpenCode | DSH | Kimi Code | ZCode | Qoder |
|---|---|---|---|---|---|---|---|---|
| Direct Lookup without task creation | Verified live (`stats`, `HAS_TASKS=no`) | Verified live (`stats`, `HAS_TASKS=no`) | Verified via local non-packaged test bridge (`stats`) | Plugin & skill live load verified (`v2.6.7`); LLM run pending API key | Verified live (`stats`, no task created) | Manifest, hook & `doctor` verified (`2.11.0`); LLM run pending `/login` | Contract & hook verified (`zcode-plugins` rules); live binary pending | Contract & skill discovery verified (`qodercli 1.2.0`); `-p` pending login |
| Single-session ideation (`init-task` -> `export`) | Verified live (`gemini-4-neon-xhigh`, `--mode strict_single`) | Verified live (`gpt-6.2-sol` `xhigh`, `network_access=true`) | Exercised end-to-end via local test bridge | Contract & `lib.js` verified; live LLM run pending provider config | Verified live (`deepseek-flash` `max`, `--mode strict_single`) | Contract & `PostToolUse` hook verified; live LLM run pending `/login` | Contract & `PostToolUse` hook verified; live ZCode run pending | Packaging, `PostToolUse` hook & skill contract verified; `-p` pending login |
| Native delegation / multi-agent | Verified live (`invoke_subagent` / Orchestrator + `worker-brief`) | Verified live (`spawn_agent`, 5 native threads) | Exercised via local bridge (`Agent` / `isolation: worktree`) | Documented for built-in `build`/`plan` + background `subagent`/`@general` | Verified live (`subagent`, `subagent_fork`; `workflow`, Team mode) | Documented for built-in `coder`/`explore`/`plan` via `worker-brief` | Documented for built-in `Agent`/`Task` via `worker-brief` | Built-in `Agent` (`general-purpose`, `Explore`, `Plan`) + `--worktree` |
| Automatic artifact validation hook | Verified (`write_file`/`edit_file`) | N/A (explicit `validate`) | Verified (`Write`/`Edit`) | Verified (`lib.js` + `execute.after` `write`/`edit`/`patch`) | N/A (explicit `validate`) | Verified (literal `kimi.plugin.json` command) | Verified (literal `hooks/hooks.json` `process` argv) | Verified (`Write`/`Edit` + `qodercli plugins validate`) |

---

## 3. Install & Quick Verification Commands

- **AGY**: `agy plugin install ./plugins/agy/insightpro` · `agy plugin validate .antigravity-plugin/marketplace.json --strict --json`
- **Codex**: `codex plugin marketplace add liuhanzuo/InsightPro-plugins` · `codex plugin add insightpro@insightpro`
- **Claude Code**: `claude plugin marketplace add liuhanzuo/InsightPro-plugins` · `claude plugin install insightpro@insightpro`
- **OpenCode (v2)**: `opencode plugin add 'git+https://github.com/liuhanzuo/InsightPro-plugins.git#path:plugins/opencode/insightpro'` (or local `opencode.jsonc` `"plugins": ["./plugins/opencode/insightpro"]`)
- **DSH**: `dsh plugin --profile tui add ./plugins/dsh/insightpro` · remote index `.dsh/plugin-market-index.json`
- **Kimi Code**: `/plugins install https://github.com/liuhanzuo/InsightPro-plugins/tree/main/plugins/kimi-code/insightpro` · `/plugins marketplace https://raw.githubusercontent.com/liuhanzuo/InsightPro-plugins/main/.kimi-code/marketplace.json`
- **ZCode**: `zcode plugins marketplace add /abs/path/to/InsightPro-plugins --scope user` · `zcode plugins install insightpro@insightpro --scope user` · `zcode plugins validate ./plugins/zcode/insightpro --json`
- **Qoder**: `qodercli plugins marketplace add liuhanzuo/InsightPro-plugins` · `qodercli plugins install insightpro@insightpro` · `qodercli plugins validate ./plugins/qoder/insightpro --strict --json`

---

## 4. Verification Scope & Honest Simulation Boundaries

Verified on macOS (`darwin-arm64`) against built `plugins/` artifacts:

1. **Deterministic Packaging, Hooks & Core Tests**: Full offline suite (`python3 scripts/build.py --check && python3 -m unittest discover -s tests -v`), covering all 8 harness bundles, exact `harness=<name>` User-Agent tagging, Draft 2020-12 schemas, symlink-safe isolation, `PostToolUse` hook wrappers (AGY, Claude Code, Qoder, Kimi Code, ZCode, OpenCode), and OpenCode `lib.js` Node ESM contract tests.
2. **Official CLI Validators & Live Loading Checks**:
   - `agy plugin validate ... --strict --json`: passed (0 errors, 0 warnings) against GitHub Release `v0.7.0`.
   - `codex`, `claude`, `dsh`, `qodercli 1.2.0`: previously verified on isolated homes (and kept passing in `test_harnesses.py`).
   - **OpenCode `v2.6.7`**: Isolated `opencode serve` booted with `plugins/opencode/insightpro` in `opencode.jsonc`; `api skill.list` returned `'insightpro'` and `plugin list --builtin` reported `insightpro` (`local`).
   - **Kimi Code `2.11.0`**: Isolated `kimi doctor` passed, and `kimi.plugin.json` / `PostToolUse` hook output (`updatedToolOutput` when untruncated `<2000` chars + `validation/hook-latest.json`) were verified directly against the bundled v2.11.0 loader (`parseManifest`, `readHooks`, `readInterface`, `updatedToolOutputDecision`).
   - **ZCode**: Validated strictly against `zai-org/zcode-plugins/scripts/validate.py` rules (kebab-case, semver, `en`+`zh-CN` `description_i18n` parity, zero symlinks, file/size caps, EN/ZH README, auto-discovered `hooks/hooks.json` without duplicate manifest `hooks` field, literal `process` hook argv).
3. **End-to-End Live Model Runs**:
   - Prior live runs verified AGY (`gemini-4-neon-xhigh` & Orchestrator), Codex (`gpt-6.2-sol` `xhigh` & `ultra`), and DSH (`deepseek-flash` `max`). Claude Code ran via a non-packaged local test bridge.

**Explicit Limitations**:
- Live Anthropic Claude, Qoder (`qodercli -p` requires login, `allow_byok: 0`), OpenCode LLM inference, Kimi Code LLM inference (requires `/login`), and the ZCode desktop/CLI binary (`@zcode/cli` is not published on npm) have **not** yet been exercised end-to-end with live model calls on this machine.
- Deterministic `validate` verifies structural schema and evidence bindings only and never certifies scientific novelty or correctness.
