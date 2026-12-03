# InsightPro plugin marketplace (Claude Code + Codex)

One plugin, `insightpro`, packaged for both Claude Code and OpenAI Codex. It gives an agent the
[InsightPro](https://lab.einsia.ai/insightpro) research library (856 AI research domains, 105k
distilled insights and problems, 256k source papers) through the public read-only API at
`https://insightpro-api.einsia.ai`, plus the InsightPro single-agent ideation protocol.
See [plugins/insightpro/README.md](plugins/insightpro/README.md) for what the skills do.

## Install

Repository: https://github.com/liuhanzuo/InsightPro-plugins

**Claude Code** (inside a session, or as `claude plugin ...` in a shell):

```text
/plugin marketplace add liuhanzuo/InsightPro-plugins
/plugin install insightpro@insightpro
```

To try it without installing: `claude --plugin-dir ./plugins/insightpro`.
Skills: `/insightpro:find-domain`, `/insightpro:search`, `/insightpro:ideate`, `/insightpro:multi`, `/insightpro:team`.

**Codex**:

```bash
codex plugin marketplace add liuhanzuo/InsightPro-plugins
codex plugin add insightpro@insightpro
```

The skills call the API over HTTPS, so allow network access in Codex's sandbox for these tasks
(for example `--sandbox workspace-write -c sandbox_workspace_write.network_access=true`).

## Layout

```text
.claude-plugin/marketplace.json     Claude Code marketplace
.agents/plugins/marketplace.json    Codex marketplace
plugins/insightpro/
  .claude-plugin/plugin.json        Claude Code manifest
  .codex-plugin/plugin.json         Codex manifest
  skills/find-domain/               find domains by meaning, preview insights and problems
  skills/search/                    entries and papers by meaning, term, entry id, paper id or arXiv id
  skills/ideate/                    full research run -> IDEAS.json, IDEA.md, SEARCH_LOG.md
  skills/multi/                     multi-author run or parallel run (orchestrator scripts/multi.py) -> IDEAS.json, SUMMARY.md
  skills/team/                      N author subagents x M ideas in the current session (copy of the orchestrator)
  agents/author.md                  Claude Code subagent used by the team skill
src/insightpro.py                   canonical client, copied into each skill by tools/sync_client.sh
tools/build_research_prompt.py      derives skills/ideate/references/research_prompt.md from the demo prompt
tools/build_multi_prompts.py        derives skills/multi/references/*.md (web version) from the demo prompt and multi-api prompts
tests/                              layout, client and multi-orchestrator checks (INSIGHTPRO_LIVE=1 adds live API checks)
docs/MULTI_AGENT_DESIGN.md          why the multi skill is built the way it is
```

## Development

```bash
sh tools/sync_client.sh                 # after editing src/insightpro.py
python3 tools/build_research_prompt.py  # after updating tools/research_prompt.source.md
python3 tools/build_multi_prompts.py    # after updating the prompt sources
INSIGHTPRO_LIVE=1 python3 -m unittest discover -s tests -v
claude plugin validate plugins/insightpro && claude plugin validate .
```

Bump `version` in both plugin manifests for every release; installed copies only update when it changes.

## License

MIT, see [LICENSE](LICENSE).
