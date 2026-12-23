# Local InsightPro Knowledge Base (`--kb`) Guide

Build fast, low-cost InsightPro Knowledge Bases from locally downloaded papers (PDFs, LaTeX source
archives/directories, and optional `.bib`/`.jsonl` sidecars) for research domains not yet covered by
the remote library, or combine local KBs with the remote API via `--federate`.

All local KB commands run through `scripts/insightpro_cli.py` and keep the host Python 3.9+ Core
zero-dependency at runtime (`PyMuPDF` / `pypdf` / `pdftotext` and `numpy` are optional accelerators).

---

## 1. Supported Local Inputs & Security Boundaries

Pass one or more `--input <path>` arguments (files, directories, or mixed archives):

- **PDF papers (`.pdf`)**: Extracted with `PyMuPDF` -> `pypdf` -> `pdftotext -layout` fallback.
- **LaTeX sources**: Directories or `.tar.gz` / `.tgz` / `.tar` / `.gz` / `.zip` archives. The LaTeX
  lexer/AST resolves the main `\documentclass` entry, expands `\input`/`\include`/`\subfile`
  (bounded depth, cycle-checked, inside source root), expands simple `\newcommand`/`\def` macros
  (such as `\ours`), strips comments/environments like `tikzpicture` and `thebibliography`, and packs
  a role-classified ~4.8k-token paper digest (`title/abstract -> problem/intro -> method ->
  experiments -> conclusion/limitations`).
- **Sidecar metadata (`.bib`, `.jsonl`)**: Automatically paired by stem/source, arXiv ID, DOI, or
  normalized title; unpublished local drafts receive deterministic `>= 10^15` local `paper_id`s
  scoped by `<kb_uid>`.
- **Archive & filesystem safety**: Tar-slip, zip-slip, archive symlinks/hardlinks, decompression
  bombs, and filesystem symlink traversals are rejected or skipped cleanly. Common API tokens are
  redacted before caching or indexing.

---

## 2. Two Low-Cost Build Workflows

Every build stores lock-free atomic checkpoints under `<kb_dir>/build/` (`sources/`, `cards/`,
`synthesis/`, `batches/`) and atomically compiles `<kb_dir>/kb.sqlite` + `<kb_dir>/kb.json`. Interrupted
builds resume at zero wasted LLM cost for already-cached papers and clusters.

### Workflow A: Direct LLM API Build (`kb build`)

Uses Python stdlib HTTP against OpenAI Responses, OpenAI Chat Completions, or Anthropic Messages APIs
with full concurrency (`--llm-workers 16`, `automatic_paid_retries == 0`, 429/503 circuit breaker):

```bash
# Initial build (use cheap small model for Map cards and optionally stronger model for Reduce)
python3 scripts/insightpro_cli.py kb build /path/to/my-kb \
  --input /path/to/papers_or_archives \
  --domain recsys --name "Recommender Systems" \
  --llm-provider openai-responses --llm-model gpt-4o-mini \
  --llm-workers 16

# Incremental addition of new papers without rebuilding untouched entry IDs
python3 scripts/insightpro_cli.py kb build /path/to/my-kb \
  --input /path/to/new_papers --add

# Offline deterministic test mode (no LLM calls, zero cost)
python3 scripts/insightpro_cli.py kb build /path/to/my-kb \
  --input /path/to/papers --domain recsys --mode heuristic
```

Pass `--embed --embed-model text-embedding-3-small` to compute optional L2-normalized `float32`
vectors for hybrid dense + lexical search.

### Workflow B: Provider-Free Host-Agent Batch Mode (`prepare-batch` / `ingest-batch`)

When running inside a logged-in coding agent without an extra API key, let the Core CLI handle all
PDF/LaTeX parsing, digest packing, $O(N \log N)$ pre-clustering, schema validation, and SQLite
compilation, while the active host agent distills the compact JSON shards:

```bash
# 1. Stage 1 ingest + Map shards -> build/batches/map_*.in.json
python3 scripts/insightpro_cli.py kb prepare-batch /path/to/my-kb \
  --input /path/to/papers --domain recsys --shard-size 5

# 2. (Host subagents read each map_*.in.json and write schema-valid map_*.out.json)
python3 scripts/insightpro_cli.py kb ingest-batch /path/to/my-kb

# 3. Pre-cluster cards -> Reduce shards build/batches/reduce_*.in.json
python3 scripts/insightpro_cli.py kb prepare-batch /path/to/my-kb --stage reduce --shard-size 5

# 4. (Host subagents synthesize reduce_*.out.json) -> compiles kb.sqlite atomically
python3 scripts/insightpro_cli.py kb ingest-batch /path/to/my-kb

# 5. Verify manifest, ENTRY_ID_RE, FTS5, paper counts, and cursor pagination
python3 scripts/insightpro_cli.py kb inspect /path/to/my-kb --check
```

Pass `--add` to `kb prepare-batch` to delta-match newly added papers against existing domain entries
and prepare only delta/new synthesis clusters. Use `kb status /path/to/my-kb` anytime to inspect
checkpoints.

---

## 3. Research, Federation, Provenance & Server Mode

- **Direct zero-daemon mode**: Pass `--kb /path/to/my-kb` (or set `INSIGHTPRO_KB_PATH`) to `stats`,
  `domains`, `names`, `domain`, `entries`, `semantic`, `search`, `entry`, `paper`, `papers`,
  `domain-context`, `init-task`, `kb-fetch`, and `worker-brief`. No background daemon needed.
- **Federated mode**: Pass `--kb /path/to/my-kb --federate` (or set `INSIGHTPRO_KB_FEDERATE=1`) to
  route domain/entry lookups O(1), split `papers` batches across local (`>= 10^15`) and remote IDs,
  and fuse `domains`, `semantic`, and `search` rankings via concurrent Weighted RRF.
- **Bounded full-text reading (`kb-fetch`)**: Once a task is initialized with `--kb`, inspect local
  paper source excerpts safely via:

  ```bash
  python3 scripts/insightpro_cli.py kb-fetch <paper_id|arxiv_id|kb_uri> \
    --task-dir <abs_task_dir> --actor <actor_id> [--start 0 --chars 18000 --find "Method"]
  ```

  This captures `source_type="paper"` snapshots (bound by `source_text_sha256` and
  `returned_text_sha256`) supporting `read_depth: "fetched"` and `--min-fetched-works`.
- **Epistemic guardrail**: `kb-fetch` never substitutes for public literature checks; passing
  `validate --require-web-crosscheck` still requires live `web-search` / `web-fetch` (or logged
  external web evidence) against arXiv, OpenAlex, Crossref, or DataCite.
- **Task origin lock**: `task.json` pins `kb_path`, `kb_origin` (`kb://<kb_uid>`), `kb_mode`, and
  `allowed_api_origins`. Do not swap a task's KB mid-flight (`ORIGIN_MISMATCH` fails validation).
- **Optional HTTP bridge**: Run `kb serve /path/to/my-kb --host 127.0.0.1 --port 8765 [--federate]`
  to expose a read-only Host-checked localhost `/api/v1/*` server when an external tool requires HTTP.
