# InsightPro plugin for Claude Code and Codex

[InsightPro](https://lab.einsia.ai/insightpro) condenses ten years of AI papers into 856 research
domains. For each domain it distils **insights** (mechanisms and regularities, with the conditions
under which they hold) and **problems** (recurring bottlenecks and open challenges), all linked to
their source papers (256k papers, 105k entries). This plugin lets a coding agent use that library
through the public, read-only InsightPro API at `https://insightpro-api.einsia.ai`. No API key and no
local database are needed.

## Install

Claude Code:

```text
/plugin marketplace add liuhanzuo/InsightPro-plugins
/plugin install insightpro@insightpro
```

Codex:

```bash
codex plugin marketplace add liuhanzuo/InsightPro-plugins
codex plugin add insightpro@insightpro
```

## Skills

| Skill | Claude Code | What it does |
|---|---|---|
| `find-domain` | `/insightpro:find-domain <question>` | Ranks the 856 domains by meaning for a question and previews the best matches' insights and problems |
| `search` | `/insightpro:search <topic or id>` | Searches insights, problems and papers by meaning or exact terms; reads entries (with when-it-works / when-it-fails evidence) and paper records by InsightPro id or arXiv id |
| `ideate` | `/insightpro:ideate <question>` | Runs the InsightPro single-agent research protocol (web-search version) and writes one novelty-checked idea to `insightpro_runs/<date>-<slug>/` as `IDEAS.json`, `IDEA.md` and `SEARCH_LOG.md`. Long-running; only starts when you invoke it |
| `multi` | `/insightpro:multi <question>` | Runs the InsightPro multi-author protocol (web version) in the background: N independent author sessions (default 6) each write M cards (default 5) in one domain, discuss each other's cards, revise or withdraw their own, and a fresh selector session ranks a Top-K (`--top`, default 5). `--mode parallel` skips discussion and selection and keeps all N x M cards. Drives the `claude` or `codex` CLI, one process per turn; takes hours. Only starts when you invoke it |
| `team` | `/insightpro:team <agents> <ideas each> <question>` | Runs N author subagents of the current conversation in parallel, each developing M ideas with the InsightPro web protocol in its own folder, then validates and merges all N x M ideas (e.g. 10 ideas = 5 agents x 2). No extra CLI login; uses the session's own model and quota. Claude Code uses the bundled `insightpro:author` subagent; Codex uses its built-in subagents. Only starts when you invoke it |

`find-domain` and `search` also trigger on their own when you ask related questions. In Codex, ask for
them by name (for example "use the InsightPro find-domain skill") or describe the task.

## Requirements

- Python 3.8 or newer (standard library only).
- Outbound HTTPS to `insightpro-api.einsia.ai`; `ideate` also needs arXiv, OpenAlex, Crossref,
  DataCite and Semantic Scholar. Codex's default sandbox may block network access: allow it for these
  tasks, or the skills will report the failure instead of answering.
- Optional: `pdftotext` (poppler-utils) lets `ideate` and `multi` read PDF sources.
- `multi` needs a logged-in `claude` CLI (Claude Code) or `codex` CLI on the machine; see `skills/multi/SKILL.md`.
- `team` needs network access for the subagents (in Codex, enable network for the session).

Set `INSIGHTPRO_API_BASE_URL` to use another InsightPro instance.

## Notes

- Entries summarise the literature at collection time. Old problems may since have been solved, and
  the library covers only part of the AI conference literature, so `ideate` checks everything
  against the public web.
- Semantic search across all domains at once is imprecise; the skills first pick domains, then
  search inside them.
- The bundled `web_search.py` and `library_client.py` are copies of `tools/` in
  [Einsia/InsightPro](https://github.com/Einsia/InsightPro) (commits `003781e` and `b19be43`).
  The ideate prompt is generated from the InsightPro demo prompt by `tools/build_research_prompt.py`.

## License

MIT, see [LICENSE](../../LICENSE) at the repository root.
