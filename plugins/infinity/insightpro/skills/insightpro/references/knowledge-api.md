# InsightPro Knowledge & Web Retrieval Guide

## 1. Endpoints and Commands

Use the Core CLI (`insightpro_cli.py`) rather than ad-hoc URL guessing. All endpoints are read-only
and require no API key. Override the default endpoint (`https://insightpro-api.einsia.ai`) with
`--base <url>` or `INSIGHTPRO_API_BASE_URL`, and request Chinese originals with `--lang zh` (IDs and
counts remain identical).

| Task | Command | Notes |
|---|---|---|
| Connectivity & counts | `stats` | Verifies network reachability before starting a run |
| Rank domains by meaning | `domains "<question>" --limit 8` | Try both colloquial and technical phrasings |
| Find domains by name/ID | `names <keywords>` | Exact substring/keyword matching across domains |
| Domain overview | `domain <domain_id> --limit 10` | Counts + top insights & problems by supporting papers |
| Page domain entries | `entries <domain_id> --kind insight\|problem\|paper --sort paper_count --limit 20` | Use `--q` to filter; `--offset` or `--after` to page |
| Domain-scoped semantic search | `semantic "<description>" --domain <id> [--kind insight\|problem]` | Always pass `--domain` once a primary domain is picked |
| Exact term / acronym search | `search "<terms>" [--domain <id>] [--fields <cols>] [--mode all\|any]` | Best for acronyms like `RLVR`, `KV cache`, `LoRA` |
| Full entry + members | `entry <entry_id> --members 10 --papers 20` | Shows `when it works / fails`, pairs, and paper IDs |
| One source paper | `paper <numeric_id \| arXiv_id \| arxiv_url>` | Prints structured card (`thesis`, `problem`, `insight`) |
| Batch papers (<= 50) | `papers <id1> <id2> ...` | Efficient batch card lookup via read-only `POST` |
| Full domain export (optional) | `domain-context <domain_id>` | Writes complete paginated `full_domain_context.jsonl` |
| Scholarly index search | `web-search "<query>" --source arxiv\|openalex\|crossref\|datacite [--sort date]` | Auto-logs captured snapshot when `--task-dir` is set |
| Forward citations | `web-citing "<arxiv_id \| doi \| exact_title>"` | OpenAlex primary, Semantic Scholar fallback |
| Read source excerpt | `web-fetch <https_url> [--start 0] [--chars 18000] [--find "Method"]` | Cached HTML/PDF (`PyMuPDF`/`pypdf`/`pdftotext`) reader; max 12 MB |
| Read local KB full text | `kb-fetch <paper_id \| arxiv_id \| kb_uri> [--start 0] [--chars 18000]` | Requires `--kb` / `--kb`-initialized task; captures `source_type="paper"` |
| Local KB & federation | Pass `--kb <kb_dir>` (and optional `--federate`) to retrieval commands & `init-task` | See `references/local-kb.md` for `kb build` & `prepare-batch` workflows |

## 2. Retrieval Strategy & Craft

1. **Locate the right domain first.** Cross-library semantic search without `--domain` mixes unrelated
   subfields. Run `domains` with 2–3 formulations, open the top candidates with `domain <id>`, and read
   statements before selecting one `primary_domain` and optional cross-domains.
2. **Balance high-support overview with targeted depth.** Sort by `paper_count` first to map core
   regularities and bottlenecks, then run `semantic --domain` and lower-support `search` queries (using
   `--fields` when targeting specific attributes) so newer or niche insights are not overlooked.
3. **arXiv search, reserve-slot throttling & citation-lag craft.** `web-search --source arxiv` joins words with
   `AND` by default, so long queries often match zero papers; use 2–4 specific terms or explicit
   `abs:"..." AND abs:"..."`. Concurrent arXiv queries coordinate across actors/processes via a shared
   reserve-slot throttle (`3.5s` default gap). Optionally set `OPENALEX_API_KEY` for OpenAlex rate limits
   (attached outbound only and never written to snapshots, logs, or error traces). Because `web-citing`
   lags recent preprints by weeks, fall back to `web-search --source arxiv --sort date` on key paper claims
   whenever forward citations return empty.
4. **Full knowledge mode (`--knowledge-mode full`).** When running in full-domain mode, use
   `domain-context <domain_id>` to capture `evidence/full_domain_context.jsonl` and read every entry in
   manageable chunks—never treat download completion as reading.
5. **Verify before citing.** An entry summary abstracts multiple member papers whose individual
   conditions may differ. Open `entry <id>` to inspect `works_when` / `fails_when`, inspect key papers via
   `paper` / `papers`, and read actual excerpts of `>= 3` key prior works via `web-fetch` (and/or
   `kb-fetch` for local KB papers; public `web-search`/`web-fetch` is still required for `novelty_check`). Check
   `source_card_available`: metadata-only records have no extracted thesis/insight fields.

## 3. Evidence Capture & Degraded Operation

- Passing `--task-dir <dir> --actor <id>` on CLI calls automatically stores immutable SHA-256 JSON
  snapshots under `evidence/responses/` and appends an auditable record to `evidence/shards/<actor>.jsonl`.
- If you also use host web search tools, call `register-evidence` to capture or cite those sources.
- If the network is blocked by a sandbox or an endpoint returns 429/5xx errors, surface the exact error
  to the user and do not fall back to memory-only IDs. If an environment cannot execute Python scripts,
  note explicitly that outputs are unverified (`verification_status: unverified`) rather than claiming a
  verified run.
