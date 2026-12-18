"""Local Knowledge Base SQLite compiler, strictly read-only query engine, and 4-signal RRF hybrid ranker."""
from array import array
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import uuid

try:
    import numpy as _np  # type: ignore
except ImportError:
    _np = None

from .. import CORE_VERSION, SCHEMA_VERSION
from ..evidence.ledger import canonical_arxiv_id, canonical_doi, parse_knowledge_origin
from ..schema import validate_schema
from ..utils import atomic_write_json, ensure_within, read_json, redact_value, sha256_bytes, utc_now
from . import KB_API_VERSION, KB_DOMAIN_ID_RE, KB_FORMAT, resolve_kb_paths
from .tokenize import (
    ALLOWED_FTS_FIELDS,
    STOPWORDS,
    expand_query_terms,
    extract_acronym_pairs,
    extract_feature_weights,
    extract_index_tokens,
    normalize_for_fts,
    sanitize_fts_query,
)


class KBNotFoundError(LookupError):
    """Raised when a requested domain, entry, or paper does not exist in the local KB."""


def _detect_fts5(conn):
    try:
        conn.execute('CREATE VIRTUAL TABLE temp._fts5_probe USING fts5(x)')
        conn.execute('DROP TABLE temp._fts5_probe')
        return True
    except sqlite3.OperationalError:
        return False


def _pack_f32(vec):
    arr = array('f', (float(x) for x in vec))
    return arr.tobytes()


def _dot_f32(blob, query_vec):
    if _np is not None:
        dv = _np.frombuffer(blob, dtype=_np.float32)
        qv = _np.asarray(query_vec, dtype=_np.float32)
        if dv.shape != qv.shape:
            return 0.0
        return float(_np.dot(dv, qv))
    arr = array('f')
    arr.frombytes(blob)
    if len(arr) != len(query_vec):
        return 0.0
    return sum(a * b for a, b in zip(arr, query_vec))


def _compute_pmi_neighbors(doc_token_sets, *, min_cooc=2, top_k=12):
    """Compute top-K high-PMI co-occurrence neighbor terms per term across KB entries."""
    n_docs = len(doc_token_sets)
    if n_docs < 2:
        return {}
    df = defaultdict(int)
    pair_df = defaultdict(int)
    for toks in doc_token_sets:
        filtered = sorted(t for t in toks if t not in STOPWORDS and (not t.isascii() or len(t) >= 2))
        if len(filtered) > 60:
            filtered = filtered[:60]
        for t in filtered:
            df[t] += 1
        for i, a in enumerate(filtered):
            for b in filtered[i + 1 :]:
                pair_df[(a, b)] += 1

    neighbors = defaultdict(list)
    for (a, b), cab in pair_df.items():
        if cab < min_cooc:
            continue
        pmi = math.log((cab * n_docs) / (df[a] * df[b]))
        if pmi <= 0.15:
            continue
        npmi = pmi / max(1e-9, -math.log(cab / n_docs))
        if npmi > 0.05:
            neighbors[a].append((b, npmi))
            neighbors[b].append((a, npmi))

    out = {}
    for term, items in neighbors.items():
        items.sort(key=lambda x: (-x[1], x[0]))
        out[term] = [(nbr, round(w * 0.35, 4)) for nbr, w in items[:top_k]]
    return out


def compile_kb_sqlite(
    kb_dir,
    *,
    manifest,
    domains,
    papers,
    entries,
    vectors=None,
):
    """Atomically compile domains, papers, full texts, entries, FTS5, TF-IDF postings, aliases, and PMI neighbors into `kb.sqlite`."""
    kb_root, sqlite_path, manifest_path = resolve_kb_paths(kb_dir)
    kb_root.mkdir(parents=True, exist_ok=True)
    ensure_within(kb_root, kb_root, check_symlinks=True)

    stage_path = kb_root / f'.kb.sqlite.{uuid.uuid4().hex[:8]}.tmp'
    if stage_path.exists():
        stage_path.unlink()

    # Recompute exact derived counts per domain cleanly from authoritative rows
    papers_by_domain = defaultdict(list)
    for p in papers:
        for dom_id in p.get('domains') or [manifest['domains'][0]['id']]:
            papers_by_domain[dom_id].append(p)

    entries_by_domain = defaultdict(list)
    for e in entries:
        entries_by_domain[e['unit']].append(e)

    domain_records = []
    for d in domains:
        did = d['id']
        if not KB_DOMAIN_ID_RE.fullmatch(did):
            raise ValueError(f'Invalid KB domain ID {did!r}; must match {KB_DOMAIN_ID_RE.pattern}')
        dpapers = papers_by_domain.get(did, [])
        dentries = entries_by_domain.get(did, [])
        n_ins = sum(1 for e in dentries if e['kind'] == 'insight')
        n_prob = sum(1 for e in dentries if e['kind'] == 'problem')
        n_cards = sum(1 for p in dpapers if p.get('source_card_available', True))
        counts = {
            'problems': n_prob,
            'insights': n_ins,
            'papers': len(dpapers),
            'source_cards': n_cards,
        }
        payload = {
            'id': did,
            'name': d['name'],
            'name_en': d.get('name_en') or d['name'],
            'name_zh': d.get('name_zh'),
            'description': d.get('description') or '',
            'description_en': d.get('description_en') or d.get('description') or '',
            'description_zh': d.get('description_zh'),
            'lines': [did],
            'directions': ['local'],
            'counts': counts,
        }
        domain_records.append((did, d, counts, payload))

    try:
        conn = sqlite3.connect(str(stage_path))
        conn.execute('PRAGMA journal_mode = OFF')
        conn.execute('PRAGMA synchronous = OFF')
        conn.execute('PRAGMA temp_store = MEMORY')
        has_fts5 = _detect_fts5(conn)

        conn.executescript(
            """
            CREATE TABLE kb_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE domains (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                name_en TEXT NOT NULL,
                name_zh TEXT,
                description TEXT NOT NULL,
                description_en TEXT NOT NULL,
                description_zh TEXT,
                insights_count INTEGER NOT NULL,
                problems_count INTEGER NOT NULL,
                papers_count INTEGER NOT NULL,
                source_cards_count INTEGER NOT NULL,
                keywords_text TEXT NOT NULL,
                payload_en_json TEXT NOT NULL,
                payload_zh_json TEXT NOT NULL
            );
            CREATE TABLE papers (
                paper_id INTEGER PRIMARY KEY,
                source_sha256 TEXT NOT NULL UNIQUE,
                text_sha256 TEXT NOT NULL,
                arxiv TEXT,
                arxiv_version INTEGER,
                doi TEXT,
                title TEXT NOT NULL,
                year INTEGER,
                venue TEXT,
                source_format TEXT NOT NULL,
                reading_basis TEXT NOT NULL,
                external_url TEXT,
                source_card_available INTEGER NOT NULL,
                domains_json TEXT NOT NULL,
                card_en_json TEXT NOT NULL,
                card_zh_json TEXT NOT NULL
            );
            CREATE INDEX idx_papers_arxiv ON papers(arxiv);
            CREATE INDEX idx_papers_doi ON papers(doi);
            CREATE TABLE paper_domains (
                domain_id TEXT NOT NULL,
                paper_id INTEGER NOT NULL,
                PRIMARY KEY (domain_id, paper_id)
            );
            CREATE INDEX idx_paper_domains_dom_pid ON paper_domains(domain_id, paper_id);
            CREATE TABLE paper_texts (
                paper_id INTEGER PRIMARY KEY,
                text_sha256 TEXT NOT NULL,
                char_count INTEGER NOT NULL,
                sections_json TEXT NOT NULL,
                full_text TEXT NOT NULL
            );
            CREATE TABLE entries (
                id TEXT PRIMARY KEY,
                unit TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('insight', 'problem')),
                tier TEXT NOT NULL,
                paper_count INTEGER NOT NULL,
                first_seen_year INTEGER,
                first_seen_paper INTEGER,
                statement TEXT NOT NULL,
                mechanism TEXT NOT NULL,
                scope TEXT NOT NULL,
                techniques_text TEXT NOT NULL,
                members_text TEXT NOT NULL,
                summary_en_json TEXT NOT NULL,
                summary_zh_json TEXT NOT NULL,
                detail_en_json TEXT NOT NULL,
                detail_zh_json TEXT NOT NULL
            );
            CREATE INDEX idx_entries_unit_kind_pc ON entries(unit, kind, paper_count DESC, id ASC);
            CREATE INDEX idx_entries_unit_kind_id ON entries(unit, kind, id ASC);
            CREATE TABLE entry_postings (
                term TEXT NOT NULL,
                entry_id TEXT NOT NULL,
                weight REAL NOT NULL,
                PRIMARY KEY (term, entry_id)
            );
            CREATE INDEX idx_entry_postings_term ON entry_postings(term);
            CREATE TABLE term_df (
                term TEXT PRIMARY KEY,
                df INTEGER NOT NULL
            );
            CREATE TABLE kb_aliases (
                alias TEXT NOT NULL,
                expansion TEXT NOT NULL,
                PRIMARY KEY (alias, expansion)
            );
            CREATE TABLE kb_term_neighbors (
                term TEXT PRIMARY KEY,
                neighbors_json TEXT NOT NULL
            );
            CREATE TABLE vectors (
                entity_kind TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                dim INTEGER NOT NULL,
                vec_f32 BLOB NOT NULL,
                PRIMARY KEY (entity_kind, entity_id)
            );
            """
        )

        if has_fts5:
            conn.executescript(
                """
                CREATE VIRTUAL TABLE entries_fts USING fts5(
                    entry_id UNINDEXED,
                    unit UNINDEXED,
                    kind UNINDEXED,
                    statement_tok,
                    mechanism_tok,
                    scope_tok,
                    techniques_tok,
                    members_tok,
                    title_tok,
                    tokenize='porter unicode61 remove_diacritics 2'
                );
                CREATE VIRTUAL TABLE papers_fts USING fts5(
                    paper_id UNINDEXED,
                    title_tok,
                    abstract_tok,
                    tokenize='porter unicode61 remove_diacritics 2'
                );
                CREATE VIRTUAL TABLE domains_fts USING fts5(
                    domain_id UNINDEXED,
                    text_tok,
                    tokenize='porter unicode61 remove_diacritics 2'
                );
                """
            )

        # Insert domains
        for did, d, counts, payload in domain_records:
            entry_titles = ' '.join(e.get('statement', '')[:200] for e in entries_by_domain.get(did, [])[:20])
            paper_titles = ' '.join(p.get('title', '') for p in papers_by_domain.get(did, [])[:40])
            kw_text = f'{did} {d["name"]} {d.get("description", "")} {paper_titles} {entry_titles}'
            payload_str = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
            conn.execute(
                """
                INSERT INTO domains (
                    id, name, name_en, name_zh, description, description_en, description_zh,
                    insights_count, problems_count, papers_count, source_cards_count,
                    keywords_text, payload_en_json, payload_zh_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did,
                    d['name'],
                    payload['name_en'],
                    payload['name_zh'],
                    payload['description'],
                    payload['description_en'],
                    payload['description_zh'],
                    counts['insights'],
                    counts['problems'],
                    counts['papers'],
                    counts['source_cards'],
                    kw_text,
                    payload_str,
                    payload_str,
                ),
            )
            if has_fts5:
                conn.execute(
                    'INSERT INTO domains_fts (domain_id, text_tok) VALUES (?, ?)',
                    (did, normalize_for_fts(kw_text)),
                )

        # Insert papers + full texts + aliases
        alias_pairs = set()
        for p in papers:
            pid = int(p['paper_id'])
            doms = p.get('domains') or [domain_records[0][0]]
            clean_card = redact_value(p.get('card') or {})
            paper_wire = {
                'paper_id': pid,
                'id': str(pid),
                'title': p['title'],
                'year': p.get('year'),
                'venue': p.get('venue'),
                'arxiv': p.get('arxiv'),
                'arxiv_version': p.get('arxiv_version'),
                'doi': p.get('doi'),
                'abstract': p.get('abstract') or '',
                'source_format': p.get('source_format', 'pdf'),
                'reading_basis': p.get('reading_basis', 'pdf_fulltext'),
                'text_sha256': p['text_sha256'],
                'char_count': p.get('char_count', len(p.get('full_text') or '')),
                'external_url': p.get('external_url'),
                'source_card_available': bool(p.get('source_card_available', True)),
                'domains': doms,
            }
            if isinstance(clean_card, dict):
                for k in (
                    'thesis',
                    'claim_type',
                    'research_object',
                    'problem',
                    'insight',
                    'technique',
                    'observations',
                    'assumptions',
                    'evaluation',
                    'boundaries',
                    'evidence',
                    'relations',
                ):
                    if k in clean_card:
                        paper_wire[k] = clean_card[k]

            card_str = json.dumps(paper_wire, ensure_ascii=False, separators=(',', ':'))
            conn.execute(
                """
                INSERT INTO papers (
                    paper_id, source_sha256, text_sha256, arxiv, arxiv_version, doi,
                    title, year, venue, source_format, reading_basis, external_url,
                    source_card_available, domains_json, card_en_json, card_zh_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    p['source_sha256'],
                    p['text_sha256'],
                    p.get('arxiv'),
                    p.get('arxiv_version'),
                    p.get('doi'),
                    p['title'],
                    p.get('year'),
                    p.get('venue'),
                    p.get('source_format', 'pdf'),
                    p.get('reading_basis', 'pdf_fulltext'),
                    p.get('external_url'),
                    1 if p.get('source_card_available', True) else 0,
                    json.dumps(doms, ensure_ascii=False),
                    card_str,
                    card_str,
                ),
            )
            for did in doms:
                conn.execute('INSERT OR IGNORE INTO paper_domains (domain_id, paper_id) VALUES (?, ?)', (did, pid))
            full_text = str(p.get('full_text') or '')
            conn.execute(
                'INSERT INTO paper_texts (paper_id, text_sha256, char_count, sections_json, full_text) VALUES (?, ?, ?, ?, ?)',
                (
                    pid,
                    p['text_sha256'],
                    len(full_text),
                    json.dumps(p.get('sections') or [], ensure_ascii=False),
                    full_text,
                ),
            )
            if has_fts5:
                conn.execute(
                    'INSERT INTO papers_fts (paper_id, title_tok, abstract_tok) VALUES (?, ?, ?)',
                    (pid, normalize_for_fts(p['title']), normalize_for_fts(p.get('abstract') or '')),
                )
            for acr, phrase in p.get('acronyms') or extract_acronym_pairs(p['title'] + '\n' + (p.get('abstract') or '')):
                alias_pairs.add((acr, phrase))

        # Insert entries, FTS5, and pure-Python TF-IDF inverted postings + PMI co-occurrence
        paper_title_map = {int(p['paper_id']): p['title'] for p in papers}
        raw_feature_rows = []
        df_counter = defaultdict(int)
        doc_token_sets = []

        for e in entries:
            eid = e['id']
            if not re.fullmatch(r'[A-Za-z0-9_-]+-[IP]\d{4,}', eid):
                raise ValueError(f'Entry ID {eid!r} must match <domain_id>-[IP]NNNN')
            stmt = str(e.get('statement') or '').strip()
            mech = str(e.get('mechanism') or '').strip()
            scope = str(e.get('scope') or '').strip()
            techs = e.get('techniques') or []
            tech_names = [t.get('name', '') for t in techs if isinstance(t, dict) and t.get('name')]
            tech_text = ' '.join(tech_names)
            members = e.get('members') or []
            members_text = ' '.join(
                ' '.join(str(m.get(k) or '') for k in ('statement', 'mechanism', 'works_when', 'fails_when'))
                for m in members
                if isinstance(m, dict)
            )
            sup_titles = ' '.join(paper_title_map.get(int(pid), '') for pid in (e.get('supporting_papers') or [])[:12])

            for acr, phrase in extract_acronym_pairs(f'{stmt}\n{mech}\n{tech_text}'):
                alias_pairs.add((acr, phrase))

            summary_obj = {
                'id': eid,
                'kind': e['kind'],
                'unit': e['unit'],
                'unit_name': e.get('unit_name') or '',
                'tier': e.get('tier', 'tail'),
                'statement': stmt,
                'mechanism': mech,
                'scope': scope,
                'techniques': techs,
                'supporting_papers': e.get('supporting_papers') or [],
                'paper_count': int(e.get('paper_count', len(e.get('supporting_papers') or []))),
                'first_seen': e.get('first_seen'),
            }
            detail_obj = dict(summary_obj)
            detail_obj.update(
                {
                    'status': e.get('status', 'local'),
                    'conditional_pairs': e.get('conditional_pairs') or [],
                    'members': members,
                }
            )
            sum_str = json.dumps(summary_obj, ensure_ascii=False, separators=(',', ':'))
            det_str = json.dumps(detail_obj, ensure_ascii=False, separators=(',', ':'))
            fs = e.get('first_seen') or {}
            conn.execute(
                """
                INSERT INTO entries (
                    id, unit, kind, tier, paper_count, first_seen_year, first_seen_paper,
                    statement, mechanism, scope, techniques_text, members_text,
                    summary_en_json, summary_zh_json, detail_en_json, detail_zh_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    e['unit'],
                    e['kind'],
                    summary_obj['tier'],
                    summary_obj['paper_count'],
                    fs.get('year'),
                    fs.get('paper'),
                    stmt,
                    mech,
                    scope,
                    tech_text,
                    members_text,
                    sum_str,
                    sum_str,
                    det_str,
                    det_str,
                ),
            )
            if has_fts5:
                conn.execute(
                    """
                    INSERT INTO entries_fts (
                        entry_id, unit, kind, statement_tok, mechanism_tok,
                        scope_tok, techniques_tok, members_tok, title_tok
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        eid,
                        e['unit'],
                        e['kind'],
                        normalize_for_fts(stmt),
                        normalize_for_fts(mech),
                        normalize_for_fts(scope),
                        normalize_for_fts(tech_text),
                        normalize_for_fts(members_text),
                        normalize_for_fts(sup_titles),
                    ),
                )

            feats = defaultdict(float)
            for ftxt, fweight in (
                (stmt, 3.0),
                (tech_text, 2.5),
                (mech, 1.6),
                (scope, 1.0),
                (members_text, 0.7),
                (sup_titles, 0.5),
            ):
                if not ftxt:
                    continue
                for term, tf in extract_feature_weights(ftxt, include_char_ngrams=True).items():
                    feats[term] += (1.0 + math.log(max(1.0, tf))) * fweight
            raw_feature_rows.append((eid, dict(feats)))
            for term in feats:
                df_counter[term] += 1
            doc_token_sets.append(set(extract_index_tokens(f'{stmt} {mech} {tech_text}')))

        n_entries = max(1, len(raw_feature_rows))
        for term, df_val in df_counter.items():
            conn.execute('INSERT INTO term_df (term, df) VALUES (?, ?)', (term, df_val))

        posting_rows = []
        for eid, feats in raw_feature_rows:
            tfidf = {}
            sq = 0.0
            for term, weighted_tf in feats.items():
                idf = math.log((1.0 + n_entries) / (1.0 + df_counter[term])) + 1.0
                val = weighted_tf * idf
                tfidf[term] = val
                sq += val * val
            norm = math.sqrt(sq) or 1.0
            for term, val in tfidf.items():
                posting_rows.append((term, eid, val / norm))
        conn.executemany('INSERT INTO entry_postings (term, entry_id, weight) VALUES (?, ?, ?)', posting_rows)

        for acr, phrase in sorted(alias_pairs):
            conn.execute('INSERT OR IGNORE INTO kb_aliases (alias, expansion) VALUES (?, ?)', (acr, phrase))

        pmi_map = _compute_pmi_neighbors(doc_token_sets)
        for term, nbrs in pmi_map.items():
            conn.execute(
                'INSERT INTO kb_term_neighbors (term, neighbors_json) VALUES (?, ?)',
                (term, json.dumps(nbrs, ensure_ascii=False)),
            )

        if vectors:
            for (ekind, eid), vec in vectors.items():
                conn.execute(
                    'INSERT OR REPLACE INTO vectors (entity_kind, entity_id, dim, vec_f32) VALUES (?, ?, ?, ?)',
                    (ekind, str(eid), len(vec), _pack_f32(vec)),
                )

        # Finalize manifest & kb_meta
        total_ins = sum(dc[2]['insights'] for dc in domain_records)
        total_prob = sum(dc[2]['problems'] for dc in domain_records)
        total_cards = sum(1 for p in papers if p.get('source_card_available', True))
        counts_summary = {
            'domains': len(domain_records),
            'papers': len(papers),
            'source_cards': total_cards,
            'insights': total_ins,
            'problems': total_prob,
            'entries': len(entries),
        }
        updated_manifest = dict(manifest)
        updated_manifest.update(
            {
                'kb_format': KB_FORMAT,
                'api_version': KB_API_VERSION,
                'core_version': CORE_VERSION,
                'schema_version': SCHEMA_VERSION,
                'sqlite_path': 'kb.sqlite',
                'domains': [
                    {
                        'id': did,
                        'name': d['name'],
                        'name_en': payload['name_en'],
                        'name_zh': payload['name_zh'],
                        'description': payload['description'],
                        'description_en': payload['description_en'],
                        'description_zh': payload['description_zh'],
                    }
                    for did, d, _, payload in domain_records
                ],
                'counts': counts_summary,
                'fts5_enabled': bool(has_fts5),
                'updated_at': utc_now(),
            }
        )
        schema_issues = validate_schema(updated_manifest, 'kb_manifest')
        if schema_issues:
            raise ValueError(f'kb.json manifest validation failed: {schema_issues[0]}')

        meta_rows = {
            'kb_format': KB_FORMAT,
            'kb_id': updated_manifest['kb_id'],
            'kb_uid': updated_manifest['kb_uid'],
            'origin_uri': updated_manifest['origin_uri'],
            'api_version': KB_API_VERSION,
            'core_version': CORE_VERSION,
            'schema_version': SCHEMA_VERSION,
            'fts5_enabled': '1' if has_fts5 else '0',
            'embedding_model': str(updated_manifest.get('embedding_model') or ''),
            'embedding_dim': str(updated_manifest.get('embedding_dim') or ''),
            'created_at': updated_manifest['created_at'],
            'updated_at': updated_manifest['updated_at'],
            'manifest_json': json.dumps(updated_manifest, ensure_ascii=False, separators=(',', ':')),
        }
        conn.executemany('INSERT INTO kb_meta (key, value) VALUES (?, ?)', list(meta_rows.items()))
        conn.execute('ANALYZE')
        conn.commit()
        conn.close()

        os.replace(str(stage_path), str(sqlite_path))
        atomic_write_json(manifest_path, updated_manifest)
        return updated_manifest
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        if stage_path.exists():
            stage_path.unlink()
        raise


class LocalKBStore:
    """Strictly read-only SQLite query engine mirroring InsightPro v1.3.0 read endpoints."""

    def __init__(self, kb_path):
        self.kb_dir, self.sqlite_path, self.manifest_path = resolve_kb_paths(kb_path)
        if not self.sqlite_path.is_file():
            raise FileNotFoundError(f'Missing compiled kb.sqlite in {self.kb_dir} (run `kb build` first)')
        with closing(self._connect()) as conn:
            rows = dict(conn.execute('SELECT key, value FROM kb_meta').fetchall())
        db_uid = rows.get('kb_uid') or ''
        db_id = rows.get('kb_id') or db_uid
        db_origin = rows.get('origin_uri') or f'kb://{db_uid}'
        manifest = read_json(self.manifest_path, default=None)
        if isinstance(manifest, dict) and manifest.get('kb_uid') and db_uid:
            if manifest['kb_uid'] != db_uid or (manifest.get('origin_uri') and manifest['origin_uri'] != db_origin):
                raise ValueError(
                    f'Corrupt local KB at {self.kb_dir}: kb.json identity ({manifest.get("kb_uid")}) '
                    f'does not match kb.sqlite metadata ({db_uid})'
                )
        self.kb_uid = db_uid or (manifest.get('kb_uid') if isinstance(manifest, dict) else '')
        self.kb_id = db_id or (manifest.get('kb_id') if isinstance(manifest, dict) else self.kb_uid)
        self.origin_uri = db_origin or f'kb://{self.kb_uid}'

    def _connect(self):
        conn = sqlite3.connect(f'file:{self.sqlite_path}?mode=ro', uri=True, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only = ON')
        return conn

    def _meta(self, conn):
        return dict(conn.execute('SELECT key, value FROM kb_meta').fetchall())

    def stats(self):
        with closing(self._connect()) as conn:
            dom_count = conn.execute('SELECT COUNT(*) FROM domains').fetchone()[0]
            ins_count = conn.execute("SELECT COUNT(*) FROM entries WHERE kind='insight'").fetchone()[0]
            prob_count = conn.execute("SELECT COUNT(*) FROM entries WHERE kind='problem'").fetchone()[0]
            paper_count = conn.execute('SELECT COUNT(*) FROM papers').fetchone()[0]
            card_count = conn.execute('SELECT COUNT(*) FROM papers WHERE source_card_available=1').fetchone()[0]
            return {
                'ok': True,
                'data': {
                    'entries': ins_count + prob_count,
                    'by_kind': {'insight': ins_count, 'problem': prob_count},
                    'units': dom_count,
                    'domains': dom_count,
                    'papers': paper_count,
                    'source_cards': card_count,
                    'kb_id': self.kb_id,
                    'kb_uid': self.kb_uid,
                    'origin_uri': self.origin_uri,
                },
            }

    def domains_list(self, q=None, limit=20, offset=0):
        limit = max(1, min(100, int(limit)))
        offset = max(0, int(offset))
        with closing(self._connect()) as conn:
            if q and str(q).strip():
                needle = f'%{str(q).strip().lower()}%'
                rows = conn.execute(
                    """
                    SELECT payload_en_json FROM domains
                    WHERE lower(id) LIKE ? OR lower(name) LIKE ? OR lower(name_en) LIKE ? OR lower(description) LIKE ?
                    ORDER BY id ASC
                    """,
                    (needle, needle, needle, needle),
                ).fetchall()
            else:
                rows = conn.execute('SELECT payload_en_json FROM domains ORDER BY id ASC').fetchall()
            total = len(rows)
            sliced = [json.loads(r[0]) for r in rows[offset : offset + limit]]
            has_more = offset + len(sliced) < total
            return {
                'ok': True,
                'data': sliced,
                'page': {
                    'count': len(sliced),
                    'total': total,
                    'limit': limit,
                    'has_more': has_more,
                    'next_offset': (offset + len(sliced)) if has_more else None,
                },
            }

    def domain_detail(self, domain_id):
        with closing(self._connect()) as conn:
            row = conn.execute('SELECT payload_en_json FROM domains WHERE id = ?', (domain_id,)).fetchone()
            if not row:
                raise KBNotFoundError(f'Unknown local KB domain: {domain_id!r}')
            return {'ok': True, 'data': json.loads(row[0])}

    def domain_overview(self, domain_id, limit=8):
        limit = max(1, min(100, int(limit)))
        with closing(self._connect()) as conn:
            drow = conn.execute('SELECT payload_en_json FROM domains WHERE id = ?', (domain_id,)).fetchone()
            if not drow:
                raise KBNotFoundError(f'Unknown local KB domain: {domain_id!r}')
            data = json.loads(drow[0])
            for kind_name, res_name in (('insight', 'insights'), ('problem', 'problems')):
                erows = conn.execute(
                    """
                    SELECT summary_en_json FROM entries
                    WHERE unit = ? AND kind = ?
                    ORDER BY paper_count DESC, id ASC
                    LIMIT ?
                    """,
                    (domain_id, kind_name, limit + 1),
                ).fetchall()
                has_more = len(erows) > limit
                data[res_name] = [json.loads(r[0]) for r in erows[:limit]]
                if has_more:
                    data[f'{res_name}_next_offset'] = limit
            return {'ok': True, 'data': data}

    def domain_entries(self, domain_id, kind, *, q=None, sort=None, mode='all', limit=20, offset=None, after=None):
        res = kind if kind.endswith('s') else kind + 's'
        if res not in ('insights', 'problems', 'papers'):
            raise ValueError(f'Invalid resource kind: {kind!r}')
        limit = max(1, min(100, int(limit)))
        with closing(self._connect()) as conn:
            if not conn.execute('SELECT 1 FROM domains WHERE id = ?', (domain_id,)).fetchone():
                raise KBNotFoundError(f'Unknown local KB domain: {domain_id!r}')

            if res == 'papers':
                if q and str(q).strip():
                    needle = f'%{str(q).strip().lower()}%'
                    all_rows = conn.execute(
                        """
                        SELECT p.card_en_json FROM papers p
                        JOIN paper_domains pd ON pd.paper_id = p.paper_id
                        WHERE pd.domain_id = ? AND lower(p.title) LIKE ?
                        ORDER BY p.paper_id ASC
                        """,
                        (domain_id, needle),
                    ).fetchall()
                    off = max(0, int(offset or 0))
                    sliced = [json.loads(r[0]) for r in all_rows[off : off + limit]]
                    has_more = off + len(sliced) < len(all_rows)
                    return {
                        'ok': True,
                        'data': sliced,
                        'page': {
                            'count': len(sliced),
                            'limit': limit,
                            'has_more': has_more,
                            'next_offset': (off + len(sliced)) if has_more else None,
                            'next_after': sliced[-1]['id'] if (has_more and sliced) else None,
                        },
                    }
                if offset is not None and after is None:
                    off = max(0, int(offset))
                    rows = conn.execute(
                        """
                        SELECT p.card_en_json FROM papers p
                        JOIN paper_domains pd ON pd.paper_id = p.paper_id
                        WHERE pd.domain_id = ?
                        ORDER BY p.paper_id ASC
                        LIMIT ? OFFSET ?
                        """,
                        (domain_id, limit + 1, off),
                    ).fetchall()
                    has_more = len(rows) > limit
                    items = [json.loads(r[0]) for r in rows[:limit]]
                    return {
                        'ok': True,
                        'data': items,
                        'page': {
                            'count': len(items),
                            'limit': limit,
                            'has_more': has_more,
                            'next_offset': (off + len(items)) if has_more else None,
                            'next_after': items[-1]['id'] if (has_more and items) else None,
                        },
                    }
                after_pid = int(after) if after is not None else -1
                rows = conn.execute(
                    """
                    SELECT p.card_en_json FROM papers p
                    JOIN paper_domains pd ON pd.paper_id = p.paper_id
                    WHERE pd.domain_id = ? AND p.paper_id > ?
                    ORDER BY p.paper_id ASC
                    LIMIT ?
                    """,
                    (domain_id, after_pid, limit + 1),
                ).fetchall()
                has_more = len(rows) > limit
                items = [json.loads(r[0]) for r in rows[:limit]]
                return {
                    'ok': True,
                    'data': items,
                    'page': {
                        'count': len(items),
                        'limit': limit,
                        'has_more': has_more,
                        'next_after': items[-1]['id'] if (has_more and items) else None,
                    },
                }

            # insights / problems
            ekind = 'insight' if res == 'insights' else 'problem'
            if q and str(q).strip():
                return self.lexical_search(
                    str(q),
                    kind=ekind,
                    domain=domain_id,
                    mode=mode,
                    limit=limit,
                    offset=int(offset or 0),
                    sort=sort,
                )

            if sort == 'paper_count':
                off = max(0, int(offset or 0))
                rows = conn.execute(
                    """
                    SELECT summary_en_json FROM entries
                    WHERE unit = ? AND kind = ?
                    ORDER BY paper_count DESC, id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (domain_id, ekind, limit + 1, off),
                ).fetchall()
                has_more = len(rows) > limit
                items = [json.loads(r[0]) for r in rows[:limit]]
                return {
                    'ok': True,
                    'data': items,
                    'page': {
                        'limit': limit,
                        'count': len(items),
                        'has_more': has_more,
                        'sort': 'paper_count',
                        'next_offset': (off + len(items)) if has_more else None,
                    },
                }

            if after is not None or offset is None:
                after_id = str(after or '')
                rows = conn.execute(
                    """
                    SELECT summary_en_json FROM entries
                    WHERE unit = ? AND kind = ? AND id > ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (domain_id, ekind, after_id, limit + 1),
                ).fetchall()
                has_more = len(rows) > limit
                items = [json.loads(r[0]) for r in rows[:limit]]
                return {
                    'ok': True,
                    'data': items,
                    'page': {
                        'limit': limit,
                        'count': len(items),
                        'has_more': has_more,
                        'sort': 'id',
                        'next_after': items[-1]['id'] if (has_more and items) else None,
                    },
                }

            off = max(0, int(offset))
            rows = conn.execute(
                """
                SELECT summary_en_json FROM entries
                WHERE unit = ? AND kind = ?
                ORDER BY id ASC
                LIMIT ? OFFSET ?
                """,
                (domain_id, ekind, limit + 1, off),
            ).fetchall()
            has_more = len(rows) > limit
            items = [json.loads(r[0]) for r in rows[:limit]]
            return {
                'ok': True,
                'data': items,
                'page': {
                    'limit': limit,
                    'count': len(items),
                    'has_more': has_more,
                    'sort': 'id',
                    'next_offset': (off + len(items)) if has_more else None,
                    'next_after': items[-1]['id'] if (has_more and items) else None,
                },
            }

    def _load_query_expansions(self, conn, query):
        tokens = extract_index_tokens(query)
        alias_map = defaultdict(list)
        neighbor_map = defaultdict(list)
        if not tokens:
            return alias_map, neighbor_map
        placeholders = ','.join('?' for _ in tokens)
        for row in conn.execute(f'SELECT alias, expansion FROM kb_aliases WHERE alias IN ({placeholders})', tokens):
            alias_map[row[0]].append(row[1])
        for row in conn.execute(f'SELECT term, neighbors_json FROM kb_term_neighbors WHERE term IN ({placeholders})', tokens):
            try:
                neighbor_map[row[0]] = json.loads(row[1])
            except ValueError:
                pass
        return alias_map, neighbor_map

    def _fts_ranked(self, conn, query, *, kind=None, domain=None, mode='all', fields=None, limit=100):
        meta = self._meta(conn)
        if meta.get('fts5_enabled') != '1':
            return []
        fts_expr = sanitize_fts_query(query, mode=mode, fields=fields)
        if not fts_expr:
            return []
        sql = [
            "SELECT entry_id, bm25(entries_fts, 0.0, 0.0, 0.0, 5.0, 3.5, 2.0, 4.5, 2.0, 2.5) AS rscore "
            "FROM entries_fts WHERE entries_fts MATCH ?"
        ]
        params = [fts_expr]
        if kind:
            sql.append('AND kind = ?')
            params.append(kind)
        if domain:
            sql.append('AND unit = ?')
            params.append(domain)
        sql.append('ORDER BY rscore ASC, entry_id ASC LIMIT ?')
        params.append(max(1, int(limit)))
        try:
            return [(row[0], float(row[1])) for row in conn.execute(' '.join(sql), params).fetchall()]
        except sqlite3.OperationalError:
            return []

    def _tfidf_ranked(self, conn, query, *, kind=None, domain=None, expand=True, limit=150):
        if expand:
            alias_map, neighbor_map = self._load_query_expansions(conn, query)
            q_weights = expand_query_terms(query, alias_map=alias_map, neighbor_map=neighbor_map)
        else:
            q_weights = extract_feature_weights(query, include_char_ngrams=True)
        if not q_weights:
            return []

        n_entries = max(1, conn.execute('SELECT COUNT(*) FROM entries').fetchone()[0])
        terms = list(q_weights.keys())
        df_map = {}
        for start in range(0, len(terms), 400):
            chunk = terms[start : start + 400]
            placeholders = ','.join('?' for _ in chunk)
            df_map.update(conn.execute(f'SELECT term, df FROM term_df WHERE term IN ({placeholders})', chunk).fetchall())

        q_tfidf = {}
        q_sq = 0.0
        for term, tf in q_weights.items():
            if term not in df_map:
                continue
            idf = math.log((1.0 + n_entries) / (1.0 + df_map[term])) + 1.0
            val = (1.0 + math.log(max(1.0, tf))) * idf
            q_tfidf[term] = val
            q_sq += val * val
        if not q_tfidf:
            return []
        q_norm = math.sqrt(q_sq) or 1.0
        q_unit = {t: v / q_norm for t, v in q_tfidf.items()}

        allowed_ids = None
        if kind or domain:
            clauses, params = [], []
            if kind:
                clauses.append('kind = ?')
                params.append(kind)
            if domain:
                clauses.append('unit = ?')
                params.append(domain)
            allowed_ids = {
                r[0] for r in conn.execute('SELECT id FROM entries WHERE ' + ' AND '.join(clauses), params).fetchall()
            }
            if not allowed_ids:
                return []

        scores = defaultdict(float)
        q_terms = list(q_unit.keys())
        for start in range(0, len(q_terms), 400):
            chunk = q_terms[start : start + 400]
            ph = ','.join('?' for _ in chunk)
            for term, eid, weight in conn.execute(
                f'SELECT term, entry_id, weight FROM entry_postings WHERE term IN ({ph})', chunk
            ):
                if allowed_ids is not None and eid not in allowed_ids:
                    continue
                scores[eid] += q_unit[term] * weight

        ranked = sorted(((s, eid) for eid, s in scores.items() if s > 0.0), key=lambda x: (-x[0], x[1]))
        return [(eid, s) for s, eid in ranked[:limit]]

    def _vector_ranked(self, conn, query_vec, *, kind=None, domain=None, limit=150):
        if not query_vec:
            return []
        rows = conn.execute(
            """
            SELECT v.entity_id, v.vec_f32 FROM vectors v
            JOIN entries e ON e.id = v.entity_id
            WHERE v.entity_kind = 'entry'
            """
            + (' AND e.kind = ?' if kind else '')
            + (' AND e.unit = ?' if domain else ''),
            tuple(x for x in (kind, domain) if x is not None),
        ).fetchall()
        scored = []
        for eid, blob in rows:
            sim = _dot_f32(blob, query_vec)
            if sim > 0.0:
                scored.append((sim, eid))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [(eid, sim) for sim, eid in scored[:limit]]

    def _load_entries_by_ids(self, conn, entry_ids):
        if not entry_ids:
            return {}
        ph = ','.join('?' for _ in entry_ids)
        rows = conn.execute(f'SELECT id, summary_en_json, paper_count FROM entries WHERE id IN ({ph})', list(entry_ids)).fetchall()
        return {r[0]: (json.loads(r[1]), int(r[2])) for r in rows}

    def lexical_search(self, query, *, kind=None, domain=None, mode='all', fields=None, limit=10, offset=0, sort=None):
        limit = max(1, min(100, int(limit)))
        offset = max(0, int(offset))
        with closing(self._connect()) as conn:
            fts_hits = self._fts_ranked(
                conn, query, kind=kind, domain=domain, mode=mode, fields=fields, limit=max(100, offset + limit + 20)
            )
            score_map = {}
            ordered_ids = []
            if fts_hits:
                for eid, bm25_score in fts_hits:
                    ordered_ids.append(eid)
                    score_map[eid] = bm25_score
            elif not fields and self._meta(conn).get('fts5_enabled') != '1':
                # Fallback only when SQLite FTS5 is unavailable in the runtime build
                tf_hits = self._tfidf_ranked(conn, query, kind=kind, domain=domain, expand=False, limit=max(100, offset + limit + 20))
                for eid, sim in tf_hits:
                    ordered_ids.append(eid)
                    score_map[eid] = -sim

            loaded = self._load_entries_by_ids(conn, ordered_ids)
            items = []
            for eid in ordered_ids:
                if eid not in loaded:
                    continue
                obj, pc = loaded[eid]
                obj = dict(obj)
                obj['score'] = round(score_map[eid], 4)
                items.append((obj, pc, score_map[eid]))

            if sort == 'id':
                items.sort(key=lambda x: x[0]['id'])
            elif sort == 'paper_count':
                items.sort(key=lambda x: (-x[1], x[2], x[0]['id']))
            total = len(items)
            page_items = [it[0] for it in items[offset : offset + limit]]
            has_more = offset + len(page_items) < total
            return {
                'ok': True,
                'data': page_items,
                'page': {
                    'limit': limit,
                    'count': len(page_items),
                    'has_more': has_more,
                    'sort': sort or 'relevance',
                    'next_offset': (offset + len(page_items)) if has_more else None,
                },
            }

    def semantic_search(self, query, *, kind=None, domain=None, limit=10, sort='relevance', query_vec=None):
        limit = max(1, min(50, int(limit)))
        with closing(self._connect()) as conn:
            fts_all = self._fts_ranked(conn, query, kind=kind, domain=domain, mode='all', limit=120)
            fts_any = self._fts_ranked(conn, query, kind=kind, domain=domain, mode='any', limit=120)
            tfidf_exact = self._tfidf_ranked(conn, query, kind=kind, domain=domain, expand=False, limit=120)
            tfidf_exp = self._tfidf_ranked(conn, query, kind=kind, domain=domain, expand=True, limit=120)
            vec_hits = self._vector_ranked(conn, query_vec, kind=kind, domain=domain, limit=120) if query_vec else []

            rrf = defaultdict(float)
            signals = [
                (0.95, fts_all),
                (0.55, fts_any),
                (0.85, tfidf_exact),
                (0.65, tfidf_exp),
            ]
            if vec_hits:
                signals.append((1.35, vec_hits))

            max_possible = sum(w / 61.0 for w, hits in signals if hits) or 1.0
            for weight, hits in signals:
                for rank, (eid, _) in enumerate(hits, 1):
                    rrf[eid] += weight / (60.0 + rank)

            loaded = self._load_entries_by_ids(conn, list(rrf.keys()))
            scored_rows = []
            for eid, rscore in rrf.items():
                if eid not in loaded:
                    continue
                obj, pc = loaded[eid]
                norm_score = min(1.0, (rscore / max_possible) + 0.015 * math.log1p(pc))
                item = dict(obj)
                item['score'] = round(norm_score, 4)
                scored_rows.append((item, pc, norm_score))

            if sort == 'paper_count':
                scored_rows.sort(key=lambda x: (-x[1], -x[2], x[0]['id']))
            else:
                scored_rows.sort(key=lambda x: (-x[2], -x[1], x[0]['id']))

            out_items = [r[0] for r in scored_rows[:limit]]
            return {
                'ok': True,
                'data': out_items,
                'page': {
                    'count': len(out_items),
                    'limit': limit,
                    'method': 'hybrid-local',
                },
            }

    def domains_search(self, query, limit=8, evidence=3, query_vec=None):
        limit = max(1, min(50, int(limit)))
        evidence = max(0, min(5, int(evidence)))
        with closing(self._connect()) as conn:
            drows = {
                r['id']: json.loads(r['payload_en_json'])
                for r in conn.execute('SELECT id, payload_en_json FROM domains').fetchall()
            }
            if not drows:
                return {'ok': True, 'data': [], 'page': {'count': 0, 'limit': limit, 'method': 'hybrid-local'}}

            # Domain-level lexical score
            dom_bm25 = {}
            meta = self._meta(conn)
            if meta.get('fts5_enabled') == '1':
                expr = sanitize_fts_query(query, mode='any')
                if expr:
                    try:
                        for rank, r in enumerate(
                            conn.execute(
                                'SELECT domain_id FROM domains_fts WHERE domains_fts MATCH ? ORDER BY bm25(domains_fts) ASC',
                                (expr,),
                            ).fetchall(),
                            1,
                        ):
                            dom_bm25[r[0]] = 1.0 / (10.0 + rank)
                    except sqlite3.OperationalError:
                        pass

        # Entry-level hybrid hits across all local domains
        top_entries = self.semantic_search(query, limit=50, sort='relevance', query_vec=query_vec)['data']
        by_dom = defaultdict(list)
        for e in top_entries:
            by_dom[e['unit']].append(e)

        ranked_domains = []
        for did, payload in drows.items():
            matches = by_dom.get(did, [])
            entry_score = sum(m.get('score', 0.0) / j for j, m in enumerate(matches[:5], 1))
            total_score = entry_score + 2.5 * dom_bm25.get(did, 0.0)
            if total_score > 0.0 or len(drows) <= limit:
                d_out = dict(payload)
                d_out['score'] = round(total_score, 4)
                d_out['matches'] = [
                    {
                        'id': m['id'],
                        'kind': m['kind'],
                        'statement': m['statement'],
                        'paper_count': m['paper_count'],
                        'score': m.get('score', 0.0),
                    }
                    for m in matches[:evidence]
                ]
                ranked_domains.append(d_out)

        ranked_domains.sort(key=lambda d: (-d['score'], d['id']))
        sliced = ranked_domains[:limit]
        return {
            'ok': True,
            'data': sliced,
            'page': {'count': len(sliced), 'limit': limit, 'method': 'hybrid-local'},
        }

    def entry(self, entry_id):
        with closing(self._connect()) as conn:
            row = conn.execute('SELECT detail_en_json FROM entries WHERE id = ?', (entry_id,)).fetchone()
            if not row:
                raise KBNotFoundError(f'Unknown local KB entry: {entry_id!r}')
            return {'ok': True, 'data': json.loads(row[0])}

    def _resolve_paper_row(self, conn, raw_key):
        s = str(raw_key or '').strip()
        if s.startswith('kb://'):
            origin = parse_knowledge_origin(s)
            if origin != ('kb', self.kb_uid):
                raise KBNotFoundError(f'KB URI authority does not match local KB {self.kb_uid!r}: {s}')
            from urllib.parse import urlsplit as _us

            m = re.fullmatch(r'/api/v1/papers/([0-9]{1,20})(?:/text)?', _us(s).path or '')
            if not m:
                return []
            s = m.group(1)
        clean_arx_key = re.sub(r'^(?:arxiv:|https?://arxiv\.org/(?:abs|pdf)/)', '', s, flags=re.I)
        if clean_arx_key.lower().endswith('.pdf'):
            clean_arx_key = clean_arx_key[:-4]
        if clean_arx_key.isdigit():
            row = conn.execute('SELECT * FROM papers WHERE paper_id = ?', (int(clean_arx_key),)).fetchone()
            return [row] if row else []
        arx = canonical_arxiv_id(s)
        if arx:
            return conn.execute('SELECT * FROM papers WHERE arxiv = ? ORDER BY paper_id ASC', (arx,)).fetchall()
        doi = canonical_doi(s)
        if doi:
            return conn.execute('SELECT * FROM papers WHERE doi = ? ORDER BY paper_id ASC', (doi,)).fetchall()
        return []

    def paper(self, key):
        with closing(self._connect()) as conn:
            rows = self._resolve_paper_row(conn, key)
            if not rows:
                s = str(key or '').strip()
                if s.isdigit():
                    raise KBNotFoundError(f'Local KB paper {s} not found')
                return {'ok': True, 'data': []}, []
            cards = [json.loads(r['card_en_json']) for r in rows]
            s_key = str(key or '').strip()
            is_single_id = s_key.isdigit() or bool(
                s_key.startswith('kb://') and re.search(r'/api/v1/papers/([0-9]{1,20})(?:/text)?$', s_key)
            )
            if len(cards) == 1 and is_single_id:
                return {'ok': True, 'data': cards[0]}, cards
            return {'ok': True, 'data': cards}, cards

    def papers_batch(self, ids):
        clean_ids = [int(x) for x in ids]
        if not 1 <= len(clean_ids) <= 50:
            raise ValueError('papers_batch accepts 1 to 50 numeric IDs')
        with closing(self._connect()) as conn:
            ph = ','.join('?' for _ in clean_ids)
            rows = conn.execute(f'SELECT paper_id, card_en_json FROM papers WHERE paper_id IN ({ph})', clean_ids).fetchall()
            by_pid = {int(r[0]): json.loads(r[1]) for r in rows}
        found = [by_pid[pid] for pid in clean_ids if pid in by_pid]
        missing = [pid for pid in clean_ids if pid not in by_pid]
        return {'ok': True, 'data': {'papers': found, 'missing_ids': missing}}

    def domain_context(self, domain_id):
        """Export every insight and problem of a domain in one consistent read-only snapshot."""
        with closing(self._connect()) as conn:
            drow = conn.execute('SELECT payload_en_json FROM domains WHERE id = ?', (domain_id,)).fetchone()
            if not drow:
                raise KBNotFoundError(f'Unknown local KB domain: {domain_id!r}')
            domain = json.loads(drow[0])
            rows = []
            counts = {}
            for resource, ekind in (('insights', 'insight'), ('problems', 'problem')):
                erows = conn.execute(
                    'SELECT summary_en_json FROM entries WHERE unit = ? AND kind = ? ORDER BY id ASC',
                    (domain_id, ekind),
                ).fetchall()
                parsed = [json.loads(r[0]) for r in erows]
                counts[resource] = len(parsed)
                rows.extend(parsed)
            manifest = {
                'domain_id': domain_id,
                'domain': domain,
                'counts': counts,
                'entries': len(rows),
                'complete': True,
                'endpoints': [
                    f'/api/v1/domains/{domain_id}/insights?limit=100',
                    f'/api/v1/domains/{domain_id}/problems?limit=100',
                ],
                'base_url': self.origin_uri,
                'retrieved_at': utc_now(),
                'scope': 'Complete local KB SQLite domain snapshot; not a substitute for public web novelty cross-checks.',
            }
            return rows, manifest

    def get_paper_text(self, key, *, start=0, chars=18000, find=None):
        """Read bounded extracted text from `paper_texts` for a local KB paper."""
        with closing(self._connect()) as conn:
            rows = self._resolve_paper_row(conn, key)
            if not rows:
                raise KBNotFoundError(f'Paper {key!r} not found in local KB {self.kb_uid}')
            p_row = rows[0]
            pid = int(p_row['paper_id'])
            t_row = conn.execute(
                'SELECT text_sha256, char_count, full_text FROM paper_texts WHERE paper_id = ?', (pid,)
            ).fetchone()
            if not t_row:
                raise KBNotFoundError(f'No extracted text stored for local KB paper {pid}')
            text = t_row['full_text'] or ''
            text_sha = t_row['text_sha256']
            title = p_row['title']
            source_format = p_row['source_format']
            reading_basis = p_row['reading_basis']
            arxiv = p_row['arxiv']
            doi = p_row['doi']

        canonical_url = f'{self.origin_uri}/api/v1/papers/{pid}/text'
        if not text:
            return {
                'url': canonical_url,
                'final_url': canonical_url,
                'paper_id': pid,
                'title': title,
                'verification_level': 'unverifiable',
                'note': 'Paper has empty extracted text.',
            }

        start = max(0, int(start))
        if find:
            matches = [m.start() for m in re.finditer(re.escape(find), text, flags=re.I)]
            if not matches:
                return {
                    'url': canonical_url,
                    'final_url': canonical_url,
                    'paper_id': pid,
                    'title': title,
                    'find': find,
                    'matches': [],
                    'total_chars': len(text),
                    'verification_level': 'unverifiable',
                    'note': 'No exact case-insensitive text match in local KB paper text.',
                }
            start = max(0, next((i for i in matches if i >= start), matches[0]) - 500)

        if start >= len(text):
            return {
                'url': canonical_url,
                'final_url': canonical_url,
                'paper_id': pid,
                'title': title,
                'out_of_range': True,
                'start_char': start,
                'end_char': len(text),
                'total_chars': len(text),
                'text': '',
                'verification_level': 'unverifiable',
                'note': 'Requested start_char is at or past end of extracted text.',
            }

        chars = max(200, min(18000, int(chars)))
        end = min(len(text), start + chars)
        chunk = text[start:end]
        return {
            'url': canonical_url,
            'final_url': canonical_url,
            'paper_id': pid,
            'title': title,
            'arxiv': arxiv,
            'doi': doi,
            'source_format': source_format,
            'reading_basis': reading_basis,
            'source_text_sha256': text_sha,
            'returned_text_sha256': sha256_bytes(chunk),
            'total_chars': len(text),
            'start_char': start,
            'end_char': end,
            'next_start_char': end if end < len(text) else None,
            'truncated': start > 0 or end < len(text),
            'text': chunk,
            'reading_scope': 'Local KB paper_texts bounded range.',
        }

    def export_existing_rows(self):
        """Return existing domain, paper, and entry dicts for incremental `--add` builds."""
        with closing(self._connect()) as conn:
            domains = [json.loads(r[0]) for r in conn.execute('SELECT payload_en_json FROM domains ORDER BY id ASC')]
            papers = []
            for r in conn.execute(
                """
                SELECT p.*, pt.sections_json, pt.full_text FROM papers p
                LEFT JOIN paper_texts pt ON pt.paper_id = p.paper_id
                ORDER BY p.paper_id ASC
                """
            ):
                card = json.loads(r['card_en_json'])
                papers.append(
                    {
                        'paper_id': int(r['paper_id']),
                        'source_sha256': r['source_sha256'],
                        'text_sha256': r['text_sha256'],
                        'arxiv': r['arxiv'],
                        'arxiv_version': r['arxiv_version'],
                        'doi': r['doi'],
                        'title': r['title'],
                        'year': r['year'],
                        'venue': r['venue'],
                        'source_format': r['source_format'],
                        'reading_basis': r['reading_basis'],
                        'external_url': r['external_url'],
                        'source_card_available': bool(r['source_card_available']),
                        'domains': json.loads(r['domains_json']),
                        'sections': json.loads(r['sections_json'] or '[]'),
                        'full_text': r['full_text'] or '',
                        'char_count': len(r['full_text'] or ''),
                        'abstract': card.get('abstract', ''),
                        'card': {k: card[k] for k in card if k not in ('paper_id', 'id', 'title', 'year', 'venue', 'arxiv', 'arxiv_version', 'doi', 'abstract', 'source_format', 'reading_basis', 'text_sha256', 'char_count', 'external_url', 'source_card_available', 'domains')},
                    }
                )
            entries = []
            for r in conn.execute('SELECT detail_en_json, techniques_text FROM entries ORDER BY id ASC'):
                obj = json.loads(r[0])
                obj['techniques_text'] = r[1]
                entries.append(obj)
            return domains, papers, entries

    def export_existing_vectors(self):
        """Return existing `(entity_kind, entity_id) -> list[float]` embeddings and metadata for incremental rebuilds."""
        with closing(self._connect()) as conn:
            meta = self._meta(conn)
            out = {}
            for ekind, eid, blob in conn.execute('SELECT entity_kind, entity_id, vec_f32 FROM vectors'):
                arr = array('f')
                arr.frombytes(blob)
                out[(ekind, eid)] = list(arr)
            return out, meta.get('embedding_model') or None, (int(meta['embedding_dim']) if (meta.get('embedding_dim') or '').isdigit() else None)


def inspect_kb(kb_path, *, check=False, show_papers=False, show_entries=False):
    """Inspect local KB integrity, schema counts, FTS index, ENTRY_ID_RE compliance, and pagination invariants."""
    from ..validation.validator import ENTRY_ID_RE

    store = LocalKBStore(kb_path)
    stats = store.stats()['data']
    report = {
        'ok': True,
        'kb_dir': str(store.kb_dir),
        'sqlite_path': str(store.sqlite_path),
        'kb_id': store.kb_id,
        'kb_uid': store.kb_uid,
        'origin_uri': store.origin_uri,
        'counts': stats,
        'errors': [],
    }
    manifest = read_json(store.manifest_path, default=None)
    if not isinstance(manifest, dict):
        report['errors'].append('Missing or unreadable kb.json manifest')
    else:
        for code, msg, path in validate_schema(manifest, 'kb_manifest'):
            report['errors'].append(f'{code} ({path}): {msg}')

    if check:
        with closing(store._connect()) as conn:
            meta = store._meta(conn)
            report['fts5_enabled'] = meta.get('fts5_enabled') == '1'
            for r in conn.execute('SELECT id FROM domains'):
                if not KB_DOMAIN_ID_RE.fullmatch(r[0]):
                    report['errors'].append(f'Invalid domain id {r[0]!r}')
            for r in conn.execute('SELECT id, unit, paper_count, detail_en_json FROM entries'):
                eid, unit, pc, det_raw = r
                if not ENTRY_ID_RE.fullmatch(eid):
                    report['errors'].append(f'Entry ID {eid!r} fails ENTRY_ID_RE')
                det = json.loads(det_raw)
                if len(set(det.get('supporting_papers') or [])) != pc:
                    report['errors'].append(f'Entry {eid} paper_count mismatch')
                if det.get('unit') != unit:
                    report['errors'].append(f'Entry {eid} unit mismatch')
            # Verify domain_context cursor pagination completeness across every domain
            for r in conn.execute('SELECT id FROM domains'):
                did = r[0]
                rows, dc_manifest = store.domain_context(did)
                if not dc_manifest.get('complete'):
                    report['errors'].append(f'domain_context incomplete for {did}')
                # Verify cursor stepping works end-to-end
                for kind in ('insight', 'problem'):
                    after = None
                    seen = set()
                    while True:
                        page_res = store.domain_entries(did, kind, limit=10, after=after)
                        for item in page_res['data']:
                            if item['id'] in seen:
                                report['errors'].append(f'Duplicate entry {item["id"]} during cursor pagination')
                            seen.add(item['id'])
                        if not page_res['page']['has_more']:
                            break
                        nxt = page_res['page'].get('next_after')
                        if not nxt or nxt == after:
                            report['errors'].append(f'Cursor stalled for {did}/{kind}')
                            break
                        after = nxt
                    expected_cnt = sum(1 for row in rows if row.get('kind') == kind)
                    if len(seen) != expected_cnt:
                        report['errors'].append(f'Cursor count mismatch for {did}/{kind}: {len(seen)} != {expected_cnt}')

    if show_papers:
        with closing(store._connect()) as conn:
            report['papers'] = [
                {
                    'paper_id': int(r['paper_id']),
                    'title': r['title'],
                    'year': r['year'],
                    'arxiv': r['arxiv'],
                    'doi': r['doi'],
                    'reading_basis': r['reading_basis'],
                    'source_format': r['source_format'],
                }
                for r in conn.execute(
                    'SELECT paper_id, title, year, arxiv, doi, reading_basis, source_format FROM papers ORDER BY paper_id ASC'
                ).fetchall()
            ]
    if show_entries:
        with closing(store._connect()) as conn:
            report['entries'] = [
                {
                    'id': r['id'],
                    'kind': r['kind'],
                    'unit': r['unit'],
                    'tier': r['tier'],
                    'paper_count': r['paper_count'],
                    'statement': r['statement'],
                }
                for r in conn.execute(
                    'SELECT id, kind, unit, tier, paper_count, statement FROM entries ORDER BY unit ASC, kind ASC, paper_count DESC, id ASC'
                ).fetchall()
            ]
    report['ok'] = len(report['errors']) == 0
    return report


__all__ = [
    'KBNotFoundError',
    'LocalKBStore',
    'compile_kb_sqlite',
    'inspect_kb',
]
