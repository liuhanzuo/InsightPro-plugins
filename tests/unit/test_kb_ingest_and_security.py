#!/usr/bin/env python3
"""Unit tests for local KB ingestion security, LaTeX lexer/AST, PDF extraction, pairing, and digests."""
import gzip
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / 'core'
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from insightpro_core.kb import LOCAL_PAPER_ID_BASE, make_kb_uid, mint_local_paper_id, normalize_domain_id  # noqa: E402
from insightpro_core.kb.ingest import discover_inputs, ingest_inputs, load_sidecar_records, pack_paper_digest  # noqa: E402
from insightpro_core.kb.latex import (  # noqa: E402
    MAX_ARCHIVE_FILES,
    UnsafeArchiveError,
    expand_macros,
    expand_tex_includes,
    extract_preamble_macros,
    load_paper_files,
    parse_bibtex_entries,
    parse_latex_source,
    select_main_tex,
    strip_latex_comments,
)
from insightpro_core.kb.pdf import extract_pdf_text_bytes, extract_pdf_text_file, sniff_pdf_metadata  # noqa: E402
from insightpro_core.kb.tokenize import strip_invisible_unicode  # noqa: E402


def _make_sample_tar_gz(path, entries):
    with tarfile.open(path, 'w:gz') as tf:
        for name, data, kind in entries:
            ti = tarfile.TarInfo(name=name)
            if kind == 'symlink':
                ti.type = tarfile.SYMTYPE
                ti.linkname = data
                tf.addfile(ti)
            elif kind == 'hardlink':
                ti.type = tarfile.LNKTYPE
                ti.linkname = data
                tf.addfile(ti)
            else:
                raw = data.encode('utf-8') if isinstance(data, str) else data
                ti.size = len(raw)
                tf.addfile(ti, io.BytesIO(raw))


def _make_sample_zip(path, entries):
    with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data, is_symlink in entries:
            zi = zipfile.ZipInfo(name)
            if is_symlink:
                zi.create_system = 3
                zi.external_attr = (0o120777 << 16)
            zf.writestr(zi, data.encode('utf-8') if isinstance(data, str) else data)


def _create_test_pdf(path, lines, *, title=None):
    try:
        import pymupdf as fitz  # type: ignore
    except ImportError:
        import fitz  # type: ignore

    doc = fitz.open()
    page = doc.new_page()
    y = 60
    for line in lines:
        page.insert_text((50, y), line, fontsize=11)
        y += 18
    if title:
        doc.set_metadata({'title': title})
    doc.save(str(path))
    doc.close()


class KBLatexAndArchiveSecurityTests(unittest.TestCase):
    def test_strip_comments_preserves_escaped_percent_and_macros_expand(self):
        tex = (
            r'\newcommand{\ours}{SparseRec}' + '\n'
            r'\newcommand{\pair}[2]{#1-over-#2}' + '\n'
            r'Gain is 12\% over baseline % drop this secret comment' + '\n'
            r'Method \ours uses \pair{listwise}{pairwise}.' + '\n'
        )
        stripped = strip_latex_comments(tex)
        self.assertIn(r'12\%', stripped)
        self.assertNotIn('drop this secret comment', stripped)

        macros = extract_preamble_macros(stripped)
        self.assertIn('ours', macros)
        self.assertIn('pair', macros)
        expanded = expand_macros(stripped, macros)
        self.assertIn('SparseRec', expanded)
        self.assertIn('listwise-over-pairwise', expanded)

    def test_tex_includes_reject_traversal_and_cycles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'paper'
            root.mkdir()
            (root / 'main.tex').write_text(
                r'\documentclass{article}\begin{document}\input{../secret.tex}\input{sec1}\end{document}',
                encoding='utf-8',
            )
            (root / 'sec1.tex').write_text(r'\section{Intro}\input{sec1}Hello world', encoding='utf-8')
            (Path(tmp) / 'secret.tex').write_text('TOP SECRET', encoding='utf-8')

            files = load_paper_files(root)
            self.assertEqual(select_main_tex(files), 'main.tex')
            expanded = expand_tex_includes(files, 'main.tex')
            self.assertNotIn('TOP SECRET', expanded)
            self.assertIn('Hello world', expanded)

    def test_latex_ast_prunes_tikz_bib_long_proofs_large_tables_and_redacts_secrets(self):
        fake_key = 'sk-' + 'abc1234567890XYZabcdefghijklmnop'
        long_proof = ' '.join(f'step{i}' for i in range(150))
        many_rows = ' \\\\\n'.join(f'M{i} & {0.5 + i * 0.01:.2f}' for i in range(25))
        tex = (
            '\\documentclass{article}\n'
            '\\newcommand{\\ours}{DualRec}\n'
            '\\title{Calibrating Sequential Recommenders}\n'
            '\\begin{document}\n'
            '\\begin{abstract}We propose \\ours for long-horizon sequence calibration under exposure bias.\\end{abstract}\n'
            '\\section{Introduction}\n'
            'Existing models degrade under selection shift \\cite{kang2018self}.\\footnote{Check ' + fake_key + '}\n'
            '\\begin{tikzpicture}\\draw (0,0) -- (1,1);\\end{tikzpicture}\n'
            '\\section{Method}\n'
            '\\ours optimizes a doubly robust risk objective.\n'
            '\\begin{proof}' + long_proof + '\\end{proof}\n'
            '\\begin{table}\\begin{tabular}{ll}\n' + many_rows + '\n\\end{tabular}\\end{table}\n'
            '\\section{Experiments}\n'
            'Measured on ML-1M arXiv:1808.09781 and DOI:10.1145/3292500.3330666.\n'
            '\\begin{thebibliography}{9}\\bibitem{kang2018self}Kang 2018\\end{thebibliography}\n'
            '\\end{document}\n'
        )
        bib = (
            '@inproceedings{kang2018self,\n'
            '  title={Self-Attentive Sequential Recommendation},\n'
            '  author={Kang, Wang-Cheng and McAuley, Julian},\n'
            '  booktitle={ICDM},\n'
            '  eprint={1808.09781},\n'
            '  doi={10.1145/3292500.3330666},\n'
            '  year={2018}\n'
            '}\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / 'src'
            pdir.mkdir()
            (pdir / 'main.tex').write_text(tex, encoding='utf-8')
            (pdir / 'refs.bib').write_text(bib, encoding='utf-8')

            parsed = parse_latex_source(pdir)
            self.assertEqual(parsed['title'], 'Calibrating Sequential Recommenders')
            self.assertIn('DualRec', parsed['abstract'])
            self.assertNotIn('\\draw (0,0)', parsed['full_text'])
            self.assertNotIn('Kang 2018', parsed['full_text'])
            self.assertNotIn(fake_key, parsed['full_text'])
            self.assertIn('proof omitted', parsed['full_text'].lower())
            self.assertNotIn('step80', parsed['full_text'])
            self.assertNotIn('\\begintabular', parsed['full_text'])
            self.assertIn('table rows omitted', parsed['full_text'].lower())
            self.assertIn('arxiv:1808.09781', parsed['cited_identifiers'])
            self.assertIn('doi:10.1145/3292500.3330666', parsed['cited_identifiers'])

            bib_entries = parse_bibtex_entries(bib)
            self.assertEqual(len(bib_entries), 1)
            self.assertEqual(bib_entries[0]['year'], 2018)

    def test_archive_security_rejects_slip_symlinks_hardlinks_and_file_bombs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            slip_tar = tdir / 'slip.tar.gz'
            _make_sample_tar_gz(slip_tar, [('../escape.tex', 'bad', 'file')])
            with self.assertRaises(UnsafeArchiveError):
                load_paper_files(slip_tar)

            sym_tar = tdir / 'sym.tar.gz'
            _make_sample_tar_gz(sym_tar, [('link.tex', '/etc/passwd', 'symlink')])
            with self.assertRaises(UnsafeArchiveError):
                load_paper_files(sym_tar)

            hard_tar = tdir / 'hard.tar.gz'
            _make_sample_tar_gz(hard_tar, [('main.tex', 'ok', 'file'), ('hl.tex', 'main.tex', 'hardlink')])
            with self.assertRaises(UnsafeArchiveError):
                load_paper_files(hard_tar)

            slip_zip = tdir / 'slip.zip'
            _make_sample_zip(slip_zip, [('../../evil.tex', 'bad', False)])
            with self.assertRaises(UnsafeArchiveError):
                load_paper_files(slip_zip)

            sym_zip = tdir / 'sym.zip'
            _make_sample_zip(sym_zip, [('link.tex', '/etc/passwd', True)])
            with self.assertRaises(UnsafeArchiveError):
                load_paper_files(sym_zip)

            bomb_zip = tdir / 'many.zip'
            entries = [(f'f{i}.tex', 'x', False) for i in range(MAX_ARCHIVE_FILES + 5)]
            _make_sample_zip(bomb_zip, entries)
            with self.assertRaises(UnsafeArchiveError):
                load_paper_files(bomb_zip)

            # Single-gzip .tex.gz loads cleanly as main.tex
            gz_path = tdir / 'single.tex.gz'
            raw_tex = r'\documentclass{article}\title{Single Gzip Paper}\begin{document}\section{Intro}Hello\end{document}'
            gz_path.write_bytes(gzip.compress(raw_tex.encode('utf-8')))
            files = load_paper_files(gz_path)
            self.assertIn('main.tex', files)
            parsed = parse_latex_source(gz_path)
            self.assertEqual(parsed['title'], 'Single Gzip Paper')

    def test_discover_inputs_skips_symlinks_and_unicode_stripping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_doc = root / 'ok.txt'
            real_doc.write_text('Real paper note', encoding='utf-8')
            outside = root / 'outside_secret.txt'
            outside.write_text('Outside note', encoding='utf-8')
            sym = root / 'link.txt'
            try:
                os.symlink(outside, sym)
            except OSError:
                self.skipTest('Symlinks unsupported in this environment')
            disc = discover_inputs([real_doc, sym])
            paths = [p.name for p in disc['text_docs']]
            self.assertEqual(paths, ['ok.txt'])

        dirty = 'Safe\u200b\u202e\U000e0020Text'
        self.assertEqual(strip_invisible_unicode(dirty), 'SafeText')


class KBPdfPairingAndDigestTests(unittest.TestCase):
    def test_pdf_extraction_sniffing_pairing_and_digest_budgeter(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            inp = work / 'inputs'
            inp.mkdir()
            kb_dir = work / 'kb'
            kb_dir.mkdir()

            pdf_path = inp / 'sasrec.pdf'
            _create_test_pdf(
                pdf_path,
                [
                    'arXiv:1808.09781v1 [cs.IR] 29 Aug 2018',
                    'Self-Attentive Sequential Recommendation',
                    'Abstract',
                    'Sequential dynamics require capturing long-range item dependencies (SASRec).',
                    '1. Introduction',
                    'RNNs struggle with sparse long sequences in RecSys (NeurIPS).',
                    'DOI: 10.1109/ICDM.2018.00035',
                ],
                title='Self-Attentive Sequential Recommendation',
            )
            txt, meta = extract_pdf_text_file(pdf_path)
            self.assertIn('SASRec', txt)
            self.assertEqual(meta['extractor'], 'pymupdf')
            txt2, _ = extract_pdf_text_bytes(pdf_path.read_bytes())
            self.assertIn('Sequential dynamics', txt2)

            sniff = sniff_pdf_metadata(txt, filename='sasrec.pdf', pdf_title=meta.get('pdf_title', ''))
            self.assertEqual(sniff['arxiv'], '1808.09781')
            self.assertEqual(sniff['year'], 2018)
            self.assertEqual(sniff['doi'], '10.1109/icdm.2018.00035')

            # Create paired LaTeX source with matching stem -> TeX+PDF modality fusion
            tex_arc = inp / 'sasrec.tar.gz'
            _make_sample_tar_gz(
                tex_arc,
                [
                    (
                        'main.tex',
                        '\\documentclass{article}\\title{Self-Attentive Sequential Recommendation}\n'
                        '\\begin{document}\\begin{abstract}Self-attention captures long-range item transitions.\\end{abstract}\n'
                        '\\section{Method}Stacked self-attention blocks with causal masking.\\end{document}',
                        'file',
                    )
                ],
            )
            # Sidecar JSONL overriding venue cleanly
            sidecar = inp / 'meta.jsonl'
            sidecar.write_text(
                json.dumps({'arxiv': '1808.09781v2', 'venue': 'ICDM', 'year': 2018}) + '\n',
                encoding='utf-8',
            )
            # Standalone local draft with no arXiv/DOI
            draft_pdf = inp / 'unpublished_draft.pdf'
            _create_test_pdf(
                draft_pdf,
                ['Debiased Contrastive Slate Ranking', 'Abstract', 'Unpublished local manuscript on slate debiasing.'],
            )

            kb_uid = make_kb_uid('recsys')
            papers, errs = ingest_inputs([inp], kb_dir=kb_dir, kb_uid=kb_uid, domain_id='recsys', workers=1)
            self.assertEqual(errs, [])
            self.assertEqual(len(papers), 2)
            sas = next(p for p in papers if p.get('arxiv') == '1808.09781')
            draft = next(p for p in papers if p['title'].startswith('Debiased Contrastive'))
            self.assertEqual(sas['source_format'], 'tex+pdf')
            self.assertEqual(sas['reading_basis'], 'tex_fulltext')
            self.assertEqual(sas['venue'], 'ICDM')
            self.assertEqual(draft['reading_basis'], 'pdf_fulltext')
            self.assertGreaterEqual(draft['paper_id'], LOCAL_PAPER_ID_BASE)

            # Budgeter preserves roles while keeping within bounded char budget
            big_sections = [
                {'heading': 'Abstract', 'role': 'abstract', 'text': 'A ' * 1500},
                {'heading': 'Introduction', 'role': 'introduction', 'text': 'I ' * 2500},
                {'heading': 'Related Work', 'role': 'related_work', 'text': 'Standard work. However prior models fail here. ' * 200},
                {'heading': 'Method', 'role': 'method', 'text': 'M ' * 6000},
                {'heading': 'Experiments', 'role': 'experiments', 'text': 'E ' * 4000},
                {'heading': 'Conclusion', 'role': 'conclusion_limitations', 'text': 'C ' * 1500},
            ]
            digest = pack_paper_digest('Big Title', 'Abs', big_sections, token_budget=1000)
            self.assertLessEqual(len(digest), 4600 + 600)
            self.assertIn('[Method]', digest)
            self.assertIn('However prior models fail', digest)

            self.assertEqual(normalize_domain_id('RecSys & Ranking!!'), 'recsys-ranking')
            used = set()
            p1 = mint_local_paper_id(kb_uid, 'same-key', used_ids=used)
            p2 = mint_local_paper_id(kb_uid, 'same-key', used_ids=used)
            self.assertNotEqual(p1, p2)

            bib_side = work / 'extra.bib'
            bib_side.write_text('@article{k1, title={Sidecar One}, year={2022}, eprint={2201.00001}}', encoding='utf-8')
            loaded_sc = load_sidecar_records([bib_side])
            self.assertEqual(loaded_sc[0]['arxiv'], '2201.00001')


if __name__ == '__main__':
    unittest.main()
