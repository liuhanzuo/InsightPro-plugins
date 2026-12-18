"""PDF text extraction (pymupdf -> pypdf -> pdftotext) and scholarly page-1 metadata sniffing."""
import io
from pathlib import Path
import re
import subprocess
import tempfile

from ..evidence.ledger import canonical_arxiv_id, canonical_doi
from .tokenize import strip_invisible_unicode

MAX_PDF_PAGES = 200
_AUTHOR_MARKER_RE = re.compile(r'[*†‡§¶⋆∗⊕]|(?:^|\s)\S+[1-9](?:,\s*|$)')
_AFFIL_WORDS = (
    '@', 'university', 'institute', 'department', 'laboratory', 'deepmind',
    'google', 'microsoft', 'amazon', 'meta ai', 'research', 'inc.', 'corp.',
)
_ARXIV_STAMP_RE = re.compile(
    r'(?:arXiv\s*:\s*|https?://arxiv\.org/(?:abs|pdf)/)([0-9]{4}\.[0-9]{4,5}(?:v\d+)?|[a-z-]+(?:\.[a-z]{2})?/[0-9]{7}(?:v\d+)?)',
    re.I,
)
_DOI_FIND_RE = re.compile(r'\b(10\.\d{4,9}/[^\s,;)\]>]+)', re.I)
_YEAR_RE = re.compile(r'\b(199\d|20[0-3]\d)\b')
_VENUE_PATTERNS = (
    (re.compile(r'\bSIGIR\b', re.I), 'SIGIR'),
    (re.compile(r'\bRecSys\b', re.I), 'RecSys'),
    (re.compile(r'\bKDD\b', re.I), 'KDD'),
    (re.compile(r'\bWWW\b|TheWebConf', re.I), 'WWW'),
    (re.compile(r'\bCIKM\b', re.I), 'CIKM'),
    (re.compile(r'\bWSDM\b', re.I), 'WSDM'),
    (re.compile(r'\bNeurIPS\b|Neural Information Processing Systems', re.I), 'NeurIPS'),
    (re.compile(r'\bICML\b|International Conference on Machine Learning', re.I), 'ICML'),
    (re.compile(r'\bICLR\b|International Conference on Learning Representations', re.I), 'ICLR'),
    (re.compile(r'\bAAAI\b', re.I), 'AAAI'),
    (re.compile(r'\bIJCAI\b', re.I), 'IJCAI'),
    (re.compile(r'\bACL\b', re.I), 'ACL'),
    (re.compile(r'\bEMNLP\b', re.I), 'EMNLP'),
    (re.compile(r'\bCVPR\b', re.I), 'CVPR'),
    (re.compile(r'\bTOIS\b|ACM Transactions on Information Systems', re.I), 'TOIS'),
    (re.compile(r'\bTKDE\b', re.I), 'TKDE'),
)


def _clean_pdf_text(text):
    clean = strip_invisible_unicode(text or '')
    clean = clean.replace('\r\n', '\n').replace('\r', '\n')
    clean = re.sub(r'-\n([a-z])', r'\1', clean)
    clean = re.sub(r'\n{3,}', '\n\n', clean)
    return clean.strip()


def _extract_with_pymupdf(raw_bytes=None, file_path=None):
    try:
        import pymupdf as fitz  # type: ignore
    except ImportError:
        try:
            import fitz  # type: ignore
        except ImportError:
            return None
    doc = fitz.open(stream=raw_bytes, filetype='pdf') if raw_bytes is not None else fitz.open(str(file_path))
    try:
        pages = [page.get_text('text') or '' for page in doc[:MAX_PDF_PAGES]]
        meta = dict(doc.metadata or {})
        return _clean_pdf_text('\n\n'.join(pages)), {
            'extractor': 'pymupdf',
            'pages': len(doc),
            'pdf_title': str(meta.get('title') or '').strip(),
        }
    finally:
        doc.close()


def _extract_with_pypdf(raw_bytes=None, file_path=None):
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError:
        return None
    stream = io.BytesIO(raw_bytes) if raw_bytes is not None else open(file_path, 'rb')
    close_stream = raw_bytes is None
    try:
        reader = PdfReader(stream)
        pages = [page.extract_text() or '' for page in reader.pages[:MAX_PDF_PAGES]]
        meta = reader.metadata or {}
        raw_title = getattr(meta, 'title', None) or (meta.get('/Title') if isinstance(meta, dict) else '')
        return _clean_pdf_text('\n\n'.join(pages)), {
            'extractor': 'pypdf',
            'pages': len(reader.pages),
            'pdf_title': str(raw_title or '').strip(),
        }
    finally:
        if close_stream:
            stream.close()


def _extract_with_pdftotext(raw_bytes=None, file_path=None, timeout=60):
    if file_path is not None:
        cmd = ['pdftotext', '-layout', '--', str(file_path), '-']
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    else:
        with tempfile.NamedTemporaryFile(suffix='.pdf') as tmp:
            tmp.write(raw_bytes)
            tmp.flush()
            proc = subprocess.run(['pdftotext', '-layout', '--', tmp.name, '-'], capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        raise ValueError('PDF text extraction failed (pdftotext error)')
    return _clean_pdf_text(proc.stdout.decode('utf-8', errors='replace')), {'extractor': 'pdftotext'}


def extract_pdf_text_bytes(raw_bytes, *, timeout=60):
    """Extract readable text from PDF bytes using `pymupdf` -> `pypdf` -> `pdftotext`."""
    last_err = None
    for fn in (_extract_with_pymupdf, _extract_with_pypdf):
        try:
            res = fn(raw_bytes=raw_bytes)
        except Exception as exc:
            last_err = exc
            res = None
        if res is not None and res[0].strip():
            return res
    try:
        res = _extract_with_pdftotext(raw_bytes=raw_bytes, timeout=timeout)
        if res[0].strip():
            return res
    except FileNotFoundError as exc:
        if last_err is not None:
            raise ValueError(f'PDF text extraction failed: {last_err}') from exc
        raise ValueError(
            'PDF text extraction requires PyMuPDF (`pip install pymupdf`), pypdf (`pip install pypdf`), '
            'or `pdftotext` (`poppler-utils`), none of which are installed.'
        ) from exc
    except (subprocess.TimeoutExpired, ValueError) as exc:
        raise ValueError(f'PDF text extraction failed: {exc}') from exc
    if last_err is not None:
        raise ValueError(f'PDF text extraction failed: {last_err}')
    return '', {'extractor': 'empty'}


def extract_pdf_text_file(path, *, timeout=60):
    """Extract readable text from a PDF file path using `pymupdf` -> `pypdf` -> `pdftotext`."""
    fpath = Path(path)
    last_err = None
    for fn in (_extract_with_pymupdf, _extract_with_pypdf):
        try:
            res = fn(file_path=fpath)
        except Exception as exc:
            last_err = exc
            res = None
        if res is not None and res[0].strip():
            return res
    try:
        res = _extract_with_pdftotext(file_path=fpath, timeout=timeout)
        if res[0].strip():
            return res
    except FileNotFoundError as exc:
        if last_err is not None:
            raise ValueError(f'PDF text extraction failed: {last_err}') from exc
        raise ValueError(
            'PDF text extraction requires PyMuPDF (`pip install pymupdf`), pypdf (`pip install pypdf`), '
            'or `pdftotext` (`poppler-utils`), none of which are installed.'
        ) from exc
    except (subprocess.TimeoutExpired, ValueError) as exc:
        raise ValueError(f'PDF text extraction failed: {exc}') from exc
    if last_err is not None:
        raise ValueError(f'PDF text extraction failed: {last_err}')
    return '', {'extractor': 'empty'}


def sniff_pdf_metadata(text, *, filename='', pdf_title=''):
    """Extract canonical arXiv ID, DOI, title candidate, abstract snippet, year, and venue from PDF text."""
    head = (text or '')[:5000]
    arxiv_raw = None
    for src in (head, filename):
        m = _ARXIV_STAMP_RE.search(src or '')
        if m:
            arxiv_raw = m.group(1)
            break
    if not arxiv_raw and filename:
        stem = Path(filename).stem
        if canonical_arxiv_id(stem):
            arxiv_raw = stem
    arxiv_base = canonical_arxiv_id(arxiv_raw) if arxiv_raw else None
    arxiv_ver = None
    if arxiv_raw:
        mv = re.search(r'v(\d+)$', arxiv_raw, re.I)
        if mv:
            arxiv_ver = int(mv.group(1))

    doi = None
    m_doi = _DOI_FIND_RE.search(head)
    if m_doi:
        doi = canonical_doi(m_doi.group(1).rstrip('.'))

    year = None
    if arxiv_base and re.match(r'^\d{4}\.', arxiv_base):
        yy = int(arxiv_base[:2])
        year = (1900 + yy) if yy >= 90 else (2000 + yy)
    if year is None:
        years = [int(y) for y in _YEAR_RE.findall(head)]
        if years:
            year = years[0]

    venue = None
    for pat, vname in _VENUE_PATTERNS:
        if pat.search(head[:2500]):
            venue = vname
            break

    title = ''
    bad_pdf_title = pdf_title.lower().strip()
    if (
        pdf_title
        and len(pdf_title) >= 8
        and not bad_pdf_title.startswith(('microsoft word', 'untitled', 'arxiv:', 'latex', 'doi:'))
        and not bad_pdf_title.endswith('.pdf')
        and not bad_pdf_title.endswith('.dvi')
    ):
        title = ' '.join(pdf_title.split())

    if not title:
        lines = [ln.strip() for ln in head.splitlines() if ln.strip()]
        cand = []
        for ln in lines[:12]:
            low = ln.lower()
            if re.match(r'^(arxiv:|preprint|published|accepted|proceedings|copyright|©|page \d+)', low):
                continue
            if any(w in low for w in _AFFIL_WORDS):
                if cand:
                    break
                continue
            if cand and (_AUTHOR_MARKER_RE.search(ln) or (len(cand) == 1 and len(ln.split()) <= 4 and ln.istitle())):
                break
            if low == 'abstract' or low.startswith('abstract—') or low.startswith('abstract:'):
                break
            if len(ln) <= 3 and ln.isdigit():
                continue
            cand.append(ln)
            if len(' '.join(cand)) > 160:
                break
        if cand:
            title = ' '.join(' '.join(cand[:3]).split())

    abstract = ''
    m_abs = re.search(r'(?:^|\n)\s*abstract\s*[:.\-—]?\s*\n?(.*?)(?:\n\s*(?:1[\s.]+introduction|keywords|ccs concepts|index terms)\b|\n\n)', head, re.I | re.S)
    if m_abs:
        abstract = ' '.join(m_abs.group(1).split())[:2000]

    return {
        'arxiv': arxiv_base,
        'arxiv_version': arxiv_ver,
        'doi': doi,
        'year': year,
        'venue': venue,
        'title': title,
        'abstract': abstract,
    }


__all__ = [
    'extract_pdf_text_bytes',
    'extract_pdf_text_file',
    'sniff_pdf_metadata',
]
