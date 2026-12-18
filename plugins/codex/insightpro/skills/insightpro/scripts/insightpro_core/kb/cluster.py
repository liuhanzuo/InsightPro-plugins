"""Zero-LLM O(N log N) object-aware pre-clustering and incremental delta matching."""
from collections import defaultdict
import math

from .tokenize import extract_feature_weights


def _build_sparse_tfidf(items, text_fn, *, boost_fn=None):
    """Build L2-normalized sparse TF-IDF vectors and inverted index in O(total_tokens)."""
    postings = defaultdict(list)
    raw_vecs = []
    df = defaultdict(int)
    n_docs = len(items)
    for idx, it in enumerate(items):
        w = extract_feature_weights(text_fn(it), include_char_ngrams=True)
        if boost_fn is not None:
            for k, v in boost_fn(it).items():
                w[k] = w.get(k, 0.0) + v
        raw_vecs.append(w)
        for term in w:
            df[term] += 1

    norm_vecs = []
    for idx, w in enumerate(raw_vecs):
        tfidf = {}
        sq = 0.0
        for term, tf in w.items():
            idf = math.log((1.0 + n_docs) / (1.0 + df[term])) + 1.0
            val = (1.0 + math.log(max(1.0, tf))) * idf
            tfidf[term] = val
            sq += val * val
        norm = math.sqrt(sq) or 1.0
        unit = {t: v / norm for t, v in tfidf.items()}
        norm_vecs.append(unit)
        for term, val in unit.items():
            postings[term].append((idx, val))
    return norm_vecs, postings, df


def _cosine_neighbors(norm_vecs, postings, cited_sets, *, top_k=12, min_sim=0.14):
    """Find top-K neighbors per item via inverted postings + shared-reference Jaccard bonus."""
    n = len(norm_vecs)
    adj = [[] for _ in range(n)]
    for i in range(n):
        scores = defaultdict(float)
        for term, wi in norm_vecs[i].items():
            for j, wj in postings.get(term, ()):
                if j != i:
                    scores[j] += wi * wj
        ci = cited_sets[i]
        if ci:
            for j in range(n):
                if j == i or not cited_sets[j]:
                    continue
                inter = len(ci & cited_sets[j])
                if inter:
                    union = len(ci | cited_sets[j])
                    scores[j] += 0.08 * (inter / union)
        ranked = sorted(((s, j) for j, s in scores.items() if s >= min_sim), reverse=True)[:top_k]
        adj[i] = [(j, s) for s, j in ranked]
    return adj


def precluster_items(items, *, min_sim=0.16, max_cluster_size=12, singleton_pack_size=8):
    """Group insight or problem items into coherent clusters (2..12) plus batched singleton packs (6..10).

    Returns list of clusters, where each cluster is a list of item dicts.
    """
    n = len(items)
    if n == 0:
        return []
    if n == 1:
        return [list(items)]

    def _text(it):
        return ' '.join(
            str(x or '')
            for x in (
                it.get('research_object'),
                it.get('research_object'),
                it.get('statement'),
                it.get('technique_name'),
                it.get('mechanism'),
                it.get('scope'),
            )
        )

    def _boost(it):
        b = {}
        obj_w = extract_feature_weights(it.get('research_object') or '', include_char_ngrams=False)
        for k, v in obj_w.items():
            b[k] = v * 1.5
        tech_w = extract_feature_weights(it.get('technique_name') or '', include_char_ngrams=False)
        for k, v in tech_w.items():
            b[k] = b.get(k, 0.0) + v * 1.2
        return b

    norm_vecs, postings, _ = _build_sparse_tfidf(items, _text, boost_fn=_boost)
    cited_sets = [set(it.get('cited_identifiers') or ()) for it in items]
    adj = _cosine_neighbors(norm_vecs, postings, cited_sets, top_k=12, min_sim=min_sim)

    # Greedy mutual-nearest-neighbor agglomerative merging capped at `max_cluster_size`
    edges = []
    for i, nbrs in enumerate(adj):
        for j, s in nbrs:
            if i < j:
                edges.append((s, i, j))
    edges.sort(reverse=True)

    parent = list(range(n))
    members = [[i] for i in range(n)]

    def _find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for sim, u, v in edges:
        if sim < min_sim:
            break
        ru, rv = _find(u), _find(v)
        if ru == rv:
            continue
        if len(members[ru]) + len(members[rv]) <= max_cluster_size:
            if len(members[ru]) < len(members[rv]):
                ru, rv = rv, ru
            parent[rv] = ru
            members[ru].extend(members[rv])
            members[rv] = []

    clusters = []
    singletons = []
    for root in range(n):
        if parent[root] != root:
            continue
        idxs = members[root]
        if len(idxs) >= 2:
            clusters.append([items[i] for i in sorted(idxs)])
        else:
            singletons.append(idxs[0])

    # Pack singletons by similarity ordering into groups of `singleton_pack_size` so Stage 4 catches synonym merges cheaply
    if singletons:
        # Nearest-neighbor chain ordering among singletons
        remaining = set(singletons)
        ordered = []
        while remaining:
            cur = min(remaining)
            remaining.remove(cur)
            ordered.append(cur)
            while remaining:
                best_nxt = None
                best_s = -1.0
                for j, s in adj[cur]:
                    if j in remaining and s > best_s:
                        best_s = s
                        best_nxt = j
                if best_nxt is None:
                    break
                remaining.remove(best_nxt)
                ordered.append(best_nxt)
                cur = best_nxt
        for start in range(0, len(ordered), max(2, singleton_pack_size)):
            chunk = ordered[start : start + max(2, singleton_pack_size)]
            clusters.append([items[i] for i in chunk])

    return clusters


def match_delta_cards(new_items, existing_entries, *, min_sim=0.22, top_k=3):
    """Route incremental new paper items against existing KB entries (`cos >= 0.22`), returning `(matched_batches, unmatched_items)`."""
    if not new_items:
        return [], []
    if not existing_entries:
        return [], list(new_items)

    def _entry_text(e):
        return ' '.join(
            str(x or '')
            for x in (
                e.get('statement'),
                e.get('mechanism'),
                e.get('scope'),
                e.get('techniques_text'),
            )
        )

    def _item_text(it):
        return ' '.join(
            str(x or '')
            for x in (
                it.get('research_object'),
                it.get('statement'),
                it.get('mechanism'),
                it.get('technique_name'),
                it.get('scope'),
            )
        )

    # Index existing entries cleanly
    n_exist = len(existing_entries)
    df = defaultdict(int)
    entry_raw = []
    for e in existing_entries:
        w = extract_feature_weights(_entry_text(e), include_char_ngrams=True)
        entry_raw.append(w)
        for t in w:
            df[t] += 1

    postings = defaultdict(list)
    for idx, w in enumerate(entry_raw):
        tfidf = {}
        sq = 0.0
        for term, tf in w.items():
            idf = math.log((1.0 + n_exist) / (1.0 + df[term])) + 1.0
            val = (1.0 + math.log(max(1.0, tf))) * idf
            tfidf[term] = val
            sq += val * val
        norm = math.sqrt(sq) or 1.0
        for term, val in tfidf.items():
            postings[term].append((idx, val / norm))

    touched = defaultdict(list)  # entry_idx -> list of new items
    unmatched = []
    for it in new_items:
        q = extract_feature_weights(_item_text(it), include_char_ngrams=True)
        q_tfidf = {}
        q_sq = 0.0
        for term, tf in q.items():
            if term not in postings:
                continue
            idf = math.log((1.0 + n_exist) / (1.0 + df[term])) + 1.0
            val = (1.0 + math.log(max(1.0, tf))) * idf
            q_tfidf[term] = val
            q_sq += val * val
        q_norm = math.sqrt(q_sq) or 1.0
        scores = defaultdict(float)
        for term, qv in q_tfidf.items():
            qu = qv / q_norm
            for e_idx, ev in postings[term]:
                scores[e_idx] += qu * ev
        ranked = sorted(((s, e_idx) for e_idx, s in scores.items() if s >= min_sim), reverse=True)[:top_k]
        if ranked:
            best_idx = ranked[0][1]
            touched[best_idx].append(it)
        else:
            unmatched.append(it)

    matched_batches = [(existing_entries[e_idx], batch) for e_idx, batch in sorted(touched.items())]
    return matched_batches, unmatched


__all__ = [
    'match_delta_cards',
    'precluster_items',
]
