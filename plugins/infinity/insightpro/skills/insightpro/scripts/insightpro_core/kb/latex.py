"""Pure-stdlib safe archive reader, single-pass LaTeX lexer, balanced-brace expander, and AST pruner."""
import gzip
import io
import os
from pathlib import Path, PurePosixPath
import re
import tarfile
import zipfile

from ..evidence.ledger import canonical_arxiv_id, canonical_doi
from ..utils import ensure_within, redact_secrets
from .tokenize import strip_invisible_unicode

MAX_ARCHIVE_FILES = 512
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_CHARS = 500_000
MAX_INCLUDE_DEPTH = 8
MAX_MACRO_DEPTH = 4
MAX_MACRO_COUNT = 256

_TEXT_EXTS = frozenset({'.tex', '.ltx', '.sty', '.cls', '.bib', '.bbl', '.txt', '.md'})

_DROP_ENVS = frozenset(
    {
        'tikzpicture',
        'pgfpicture',
        'pspicture',
        'thebibliography',
        'acks',
        'acknowledgments',
        'acknowledgements',
        'IEEEbiography',
        'IEEEbiographynophoto',
        'comment',
        'filecontents',
        'filecontents*',
    }
)
_TABLE_ENVS = frozenset({'table', 'table*', 'tabular', 'tabular*', 'tabularx', 'longtable'})
_DROP_TEXT_CMDS = frozenset(
    {
        'phantom',
        'hphantom',
        'vphantom',
        'bibliography',
        'bibliographystyle',
        'vspace',
        'hspace',
        'vskip',
        'hskip',
        'label',
        'pageref',
        'setlength',
        'addtolength',
        'usepackage',
        'documentclass',
        'graphicspath',
        'includegraphics',
        'color',
        'textcolor',
    }
)
_UNWRAP_CMDS = frozenset(
    {
        'textbf',
        'textit',
        'emph',
        'text',
        'mathrm',
        'mathbf',
        'mathit',
        'mathcal',
        'mathbb',
        'mathsf',
        'texttt',
        'underline',
        'mbox',
        'hbox',
        'textsc',
        'textsf',
        'url',
        'href',
        'footnote',
        'title',
    }
)
_SECTION_CMDS = {
    'chapter': 1,
    'chapter*': 1,
    'section': 1,
    'section*': 1,
    'subsection': 2,
    'subsection*': 2,
    'subsubsection': 3,
    'subsubsection*': 3,
    'paragraph': 4,
}


class UnsafeArchiveError(ValueError):
    """Raised when an archive or source directory violates path, symlink, or size invariants."""


def _validate_rel_member(raw_name):
    name = str(raw_name or '').replace('\\', '/')
    if not name or '\x00' in name or name.startswith('/'):
        raise UnsafeArchiveError(f'Unsafe archive member path: {raw_name!r}')
    if re.match(r'^[A-Za-z]:', name):
        raise UnsafeArchiveError(f'Unsafe drive path in archive: {raw_name!r}')
    parts = []
    for seg in name.split('/'):
        if seg in ('', '.'):
            continue
        if seg == '..':
            raise UnsafeArchiveError(f'Path traversal in archive member: {raw_name!r}')
        parts.append(seg)
    if not parts:
        return ''
    return PurePosixPath(*parts).as_posix()


def _decode_tex_bytes(raw_bytes):
    for enc in ('utf-8-sig', 'utf-8', 'cp1252', 'gb18030', 'latin-1'):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode('utf-8', errors='replace')


def load_paper_files(source_path):
    """Safely load `.tex/.bib/.bbl` text files from a file, directory, zip, or tar archive into memory."""
    src = Path(source_path)
    if os.path.islink(src):
        raise UnsafeArchiveError(f'Symlinked paper source path is not allowed: {src}')
    if not src.exists():
        raise FileNotFoundError(f'Missing paper source: {src}')

    files = {}
    if src.is_dir():
        root = src.resolve()
        ensure_within(root, root, check_symlinks=True)
        total_bytes = 0
        file_count = 0
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dp = Path(dirpath)
            # Prune and reject any symlinked subdirectories explicitly
            kept_dirs = []
            for d in sorted(dirnames):
                sub = dp / d
                if sub.is_symlink():
                    raise UnsafeArchiveError(f'Symlinked subdirectory not allowed inside paper dir: {sub}')
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                fp = dp / fname
                if fp.is_symlink():
                    raise UnsafeArchiveError(f'Symlinked file not allowed inside paper dir: {fp}')
                ensure_within(fp, root, check_symlinks=True)
                file_count += 1
                if file_count > MAX_ARCHIVE_FILES:
                    raise UnsafeArchiveError(f'Paper directory exceeds {MAX_ARCHIVE_FILES} file cap')
                st = fp.stat()
                if st.st_size > MAX_MEMBER_BYTES:
                    continue
                total_bytes += st.st_size
                if total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                    raise UnsafeArchiveError(f'Paper directory exceeds {MAX_ARCHIVE_TOTAL_BYTES} byte cap')
                if fp.suffix.lower() in _TEXT_EXTS:
                    rel = fp.relative_to(root).as_posix()
                    files[rel] = _decode_tex_bytes(fp.read_bytes())
        return files

    if not src.is_file():
        raise UnsafeArchiveError(f'Unsupported paper source type: {src}')

    lower_name = src.name.lower()
    if lower_name.endswith('.tex') or lower_name.endswith('.ltx'):
        if src.stat().st_size > MAX_MEMBER_BYTES:
            raise UnsafeArchiveError(f'TeX file exceeds {MAX_MEMBER_BYTES} bytes: {src}')
        raw = src.read_bytes()
        if len(raw) > MAX_MEMBER_BYTES:
            raise UnsafeArchiveError(f'TeX file exceeds {MAX_MEMBER_BYTES} bytes: {src}')
        files[src.name] = _decode_tex_bytes(raw)
        return files

    if lower_name.endswith('.zip'):
        total_bytes = 0
        file_count = 0
        with zipfile.ZipFile(src, 'r') as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ARCHIVE_FILES * 2:
                raise UnsafeArchiveError(f'Zip archive exceeds {MAX_ARCHIVE_FILES} member cap')
            for info in infos:
                if info.is_dir():
                    continue
                mode_type = (info.external_attr >> 16) & 0o170000
                if mode_type == 0o120000:
                    raise UnsafeArchiveError(f'Zip symlink member rejected: {info.filename!r}')
                rel = _validate_rel_member(info.filename)
                if not rel:
                    continue
                file_count += 1
                if file_count > MAX_ARCHIVE_FILES:
                    raise UnsafeArchiveError(f'Zip archive exceeds {MAX_ARCHIVE_FILES} member cap')
                if info.file_size > MAX_MEMBER_BYTES:
                    raise UnsafeArchiveError(f'Zip member exceeds {MAX_MEMBER_BYTES} byte cap: {rel}')
                with zf.open(info, 'r') as fh:
                    raw = fh.read(MAX_MEMBER_BYTES + 1)
                if len(raw) > MAX_MEMBER_BYTES:
                    raise UnsafeArchiveError(f'Decompressed zip member exceeds {MAX_MEMBER_BYTES} bytes: {rel}')
                total_bytes += len(raw)
                if total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                    raise UnsafeArchiveError(f'Zip archive exceeds {MAX_ARCHIVE_TOTAL_BYTES} total byte cap')
                if PurePosixPath(rel).suffix.lower() in _TEXT_EXTS:
                    files[rel] = _decode_tex_bytes(raw)
        return files

    # Tar archive (.tar.gz / .tgz / .tar.bz2 / .tar.xz / .tar) or single gzipped .tex
    try:
        with tarfile.open(src, 'r:*') as tf:
            total_bytes = 0
            file_count = 0
            for member in tf:
                if member.isdir():
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    raise UnsafeArchiveError(f'Unsafe non-regular tar member rejected: {member.name!r}')
                rel = _validate_rel_member(member.name)
                if not rel:
                    continue
                file_count += 1
                if file_count > MAX_ARCHIVE_FILES:
                    raise UnsafeArchiveError(f'Tar archive exceeds {MAX_ARCHIVE_FILES} member cap')
                if member.size < 0 or member.size > MAX_MEMBER_BYTES:
                    raise UnsafeArchiveError(f'Tar member exceeds {MAX_MEMBER_BYTES} byte cap: {rel}')
                if PurePosixPath(rel).suffix.lower() in _TEXT_EXTS:
                    fh = tf.extractfile(member)
                    if fh is None:
                        continue
                    with fh:
                        raw = fh.read(MAX_MEMBER_BYTES + 1)
                    if len(raw) > MAX_MEMBER_BYTES:
                        raise UnsafeArchiveError(f'Extracted tar member exceeds {MAX_MEMBER_BYTES} bytes: {rel}')
                    total_bytes += len(raw)
                    if total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                        raise UnsafeArchiveError(f'Tar archive exceeds {MAX_ARCHIVE_TOTAL_BYTES} total byte cap')
                    files[rel] = _decode_tex_bytes(raw)
                else:
                    total_bytes += member.size
                    if total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                        raise UnsafeArchiveError(f'Tar archive exceeds {MAX_ARCHIVE_TOTAL_BYTES} total byte cap')
        return files
    except tarfile.ReadError as tar_exc:
        # Handle arXiv single-file gzipped TeX sources gracefully
        try:
            with gzip.open(src, 'rb') as gz:
                raw = gz.read(MAX_MEMBER_BYTES + 1)
            if len(raw) > MAX_MEMBER_BYTES:
                raise UnsafeArchiveError(f'Gzipped TeX source exceeds {MAX_MEMBER_BYTES} bytes')
            text = _decode_tex_bytes(raw)
            if '\\documentclass' in text or '\\begin{document}' in text or '\\section' in text:
                files['main.tex'] = text
                return files
        except (OSError, EOFError):
            pass
        raise UnsafeArchiveError(f'Unreadable TeX archive {src}: {tar_exc}') from tar_exc


def strip_latex_comments(text):
    """Strip unescaped `%` LaTeX comments in a single pass while preserving `\\%`, URLs, and verbatim blocks."""
    out = []
    n = len(text)
    i = 0
    in_verbatim = False
    while i < n:
        if in_verbatim:
            end_pos = -1
            for env in ('verbatim', 'lstlisting', 'minted'):
                marker = f'\\end{{{env}}}'
                if text.startswith(marker, i):
                    end_pos = i + len(marker)
                    break
            if end_pos != -1:
                out.append(text[i:end_pos])
                i = end_pos
                in_verbatim = False
            else:
                out.append(text[i])
                i += 1
            continue

        if text.startswith('\\begin{verbatim}', i) or text.startswith('\\begin{lstlisting}', i) or text.startswith('\\begin{minted}', i):
            in_verbatim = True
            brace_end = text.find('}', i)
            out.append(text[i : brace_end + 1])
            i = brace_end + 1
            continue

        ch = text[i]
        if ch == '\\':
            # Count consecutive backslashes cleanly to handle \\% (escaped newline + comment) vs \% (literal percent)
            j = i
            while j < n and text[j] == '\\':
                j += 1
            out.append(text[i:j])
            if j < n and text[j] == '%':
                if (j - i) % 2 == 1:
                    out.append('%')
                    i = j + 1
                else:
                    # Even backslashes -> unescaped comment begins at j
                    k = text.find('\n', j)
                    if k == -1:
                        break
                    out.append('\n')
                    i = k + 1
            else:
                i = j
            continue

        if ch == '%':
            k = text.find('\n', i)
            if k == -1:
                break
            out.append('\n')
            i = k + 1
            continue

        out.append(ch)
        i += 1
    return ''.join(out)


def _skip_ws(text, pos):
    n = len(text)
    while pos < n and text[pos] in ' \t\r\n':
        pos += 1
    return pos


def _read_balanced(text, pos, open_ch='{', close_ch='}'):
    """Read a balanced `{...}` or `[...]` group starting at `pos`, returning `(inner_str, next_pos)` or `(None, pos)`."""
    n = len(text)
    pos = _skip_ws(text, pos)
    if pos >= n or text[pos] != open_ch:
        return None, pos
    depth = 1
    i = pos + 1
    while i < n and depth > 0:
        ch = text[i]
        if ch == '\\':
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[pos + 1 : i], i + 1
        i += 1
    return None, pos


def _read_command_name(text, pos):
    """Starting at backslash index `pos`, return `(cmd_name, next_pos)`."""
    n = len(text)
    i = pos + 1
    if i >= n:
        return '', i
    if not text[i].isalpha():
        return text[i], i + 1
    while i < n and (text[i].isalpha() or text[i] == '*'):
        i += 1
    return text[pos + 1 : i], i


def select_main_tex(files):
    """Score all `.tex` files structurally to locate the primary paper entrypoint."""
    tex_keys = sorted(k for k in files if k.lower().endswith(('.tex', '.ltx')))
    if not tex_keys:
        return None
    if len(tex_keys) == 1:
        return tex_keys[0]

    best_key = tex_keys[0]
    best_score = -10**9
    for key in tex_keys:
        clean = strip_latex_comments(files[key])
        score = 0
        if '\\begin{document}' in clean:
            score += 120
        if '\\documentclass' in clean:
            score += 60
        if '\\begin{abstract}' in clean or '\\abstract{' in clean:
            score += 25
        sec_count = len(re.findall(r'\\(?:section|chapter)\*?(?:\[[^\]]*\])?\{', clean))
        score += min(100, sec_count * 10)
        score += min(30, len(clean) // 2000)
        if 'standalone' in clean[:400] or ('\\begin{tikzpicture}' in clean and sec_count == 0):
            score -= 80
        if PurePosixPath(key).name.lower() in ('main.tex', 'paper.tex', 'ms.tex', 'root.tex'):
            score += 15
        if score > best_score:
            best_score = score
            best_key = key
    return best_key


def _resolve_virtual_tex(files, current_file, raw_target):
    target = str(raw_target or '').strip().strip('"').strip("'")
    if not target or '\x00' in target or target.startswith('/'):
        return None
    norm = target.replace('\\', '/')
    if '..' in PurePosixPath(norm).parts:
        return None
    cur_dir = PurePosixPath(current_file).parent
    candidates = []
    for base_dir in (cur_dir, PurePosixPath('.')):
        rel = (base_dir / norm).as_posix().lstrip('./')
        candidates.append(rel)
        if not rel.lower().endswith(('.tex', '.ltx')):
            candidates.append(rel + '.tex')
            candidates.append(rel + '.ltx')
    for cand in candidates:
        if cand in files:
            return cand
    return None


def expand_tex_includes(files, entry_file, *, max_depth=MAX_INCLUDE_DEPTH, max_chars=MAX_EXPANDED_CHARS):
    """Expand `\\input`, `\\include`, and `\\subfile` safely within `files` (cycle-free and bounded)."""
    total_chars = [0]

    def _expand(file_key, stack, depth):
        if depth > max_depth:
            return ''
        raw = strip_latex_comments(files.get(file_key, ''))
        out = []
        i = 0
        n = len(raw)
        while i < n:
            if total_chars[0] >= max_chars:
                break
            ch = raw[i]
            if ch == '\\':
                cmd, nxt = _read_command_name(raw, i)
                if cmd in ('input', 'include', 'subfile'):
                    arg, after_arg = _read_balanced(raw, nxt)
                    if arg is not None:
                        resolved = _resolve_virtual_tex(files, file_key, arg)
                        if resolved and resolved not in stack:
                            chunk = _expand(resolved, stack | {resolved}, depth + 1)
                            out.append('\n')
                            out.append(chunk)
                            out.append('\n')
                        i = after_arg
                        continue
                end_cmd = nxt
                piece = raw[i:end_cmd]
                out.append(piece)
                total_chars[0] += len(piece)
                i = end_cmd
            else:
                out.append(ch)
                total_chars[0] += 1
                i += 1
        return ''.join(out)

    return _expand(entry_file, {entry_file}, 0)


def extract_preamble_macros(preamble):
    """Parse bounded 0–3 argument semantic macros (`\\newcommand`, `\\renewcommand`, `\\providecommand`, `\\def`)."""
    macros = {}
    i = 0
    n = len(preamble)
    while i < n and len(macros) < MAX_MACRO_COUNT:
        if preamble[i] != '\\':
            i += 1
            continue
        cmd, pos = _read_command_name(preamble, i)
        if cmd in ('newcommand', 'newcommand*', 'renewcommand', 'renewcommand*', 'providecommand', 'providecommand*'):
            name_raw, p1 = _read_balanced(preamble, pos)
            if not name_raw:
                # Try unbraced \newcommand\foo{...}
                p_skip = _skip_ws(preamble, pos)
                if p_skip < n and preamble[p_skip] == '\\':
                    mname, p1 = _read_command_name(preamble, p_skip)
                else:
                    i = pos
                    continue
            else:
                mname = name_raw.strip().lstrip('\\')
            if not mname or not re.fullmatch(r'[A-Za-z]+', mname):
                i = p1
                continue
            nargs = 0
            opt_raw, p2 = _read_balanced(preamble, p1, '[', ']')
            if opt_raw is not None:
                try:
                    nargs = max(0, min(3, int(opt_raw.strip())))
                except ValueError:
                    i = p2
                    continue
                p1 = p2
            # Optional default arg [default]
            def_opt, p3 = _read_balanced(preamble, p1, '[', ']')
            if def_opt is not None:
                p1 = p3
            body, p_end = _read_balanced(preamble, p1)
            if body is not None and len(body) <= 400 and mname not in _DROP_TEXT_CMDS and mname not in _SECTION_CMDS:
                macros[mname] = (nargs, body)
                i = p_end
                continue
            i = pos
        elif cmd == 'def':
            p_skip = _skip_ws(preamble, pos)
            if p_skip < n and preamble[p_skip] == '\\':
                mname, p1 = _read_command_name(preamble, p_skip)
                if mname and re.fullmatch(r'[A-Za-z]+', mname):
                    body, p_end = _read_balanced(preamble, p1)
                    if body is not None and len(body) <= 300 and mname not in _DROP_TEXT_CMDS:
                        macros[mname] = (0, body)
                        i = p_end
                        continue
            i = pos
        else:
            i = pos
    return macros


def expand_macros(text, macros, *, max_depth=MAX_MACRO_DEPTH, max_chars=MAX_EXPANDED_CHARS):
    """Expand extracted user macros safely with bounded recursion and output budget."""
    if not macros:
        return text

    def _sub(src, depth):
        if depth >= max_depth:
            return src
        out = []
        i = 0
        n = len(src)
        total = 0
        while i < n and total < max_chars:
            if src[i] == '\\':
                cmd, nxt = _read_command_name(src, i)
                if cmd in macros:
                    nargs, template = macros[cmd]
                    args = []
                    cur = nxt
                    ok = True
                    for _ in range(nargs):
                        arg_val, cur = _read_balanced(src, cur)
                        if arg_val is None:
                            ok = False
                            break
                        args.append(arg_val)
                    if ok:
                        rep = template
                        for idx, aval in enumerate(args, 1):
                            rep = rep.replace(f'#{idx}', aval)
                        expanded = _sub(rep, depth + 1)
                        out.append(expanded)
                        total += len(expanded)
                        i = cur
                        continue
                piece = src[i:nxt]
                out.append(piece)
                total += len(piece)
                i = nxt
            else:
                out.append(src[i])
                total += 1
                i += 1
        return ''.join(out)

    return _sub(text, 0)


def _find_env_end(text, start_pos, env_name):
    """Find matching `\\end{env_name}` tracking nested environments of the same name."""
    open_pat = f'\\begin{{{env_name}}}'
    close_pat = f'\\end{{{env_name}}}'
    depth = 1
    i = start_pos
    n = len(text)
    while i < n and depth > 0:
        if text[i] == '\\':
            if text.startswith(open_pat, i):
                depth += 1
                i += len(open_pat)
                continue
            if text.startswith(close_pat, i):
                depth -= 1
                if depth == 0:
                    return text[start_pos:i], i + len(close_pat)
                i += len(close_pat)
                continue
            i += 2
            continue
        i += 1
    return text[start_pos:], n


def _strip_tex_markup(text):
    """Convert clean LaTeX inline markup into readable text while preserving math tokens."""
    if not text:
        return ''
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '\\':
            cmd, nxt = _read_command_name(text, i)
            if cmd in ('%', '&', '_', '#', '$', '{', '}'):
                out.append(cmd)
                i = nxt
                continue
            if cmd in ('\\', 'newline'):
                out.append(' ')
                i = nxt
                continue
            if cmd in _DROP_TEXT_CMDS:
                _, cur = _read_balanced(text, nxt, '[', ']')
                arg, cur2 = _read_balanced(text, cur)
                i = cur2 if arg is not None else nxt
                continue
            if cmd in ('cite', 'citep', 'citet', 'citealp', 'citealt', 'autoref', 'cref', 'ref', 'eqref'):
                _, cur = _read_balanced(text, nxt, '[', ']')
                arg, cur2 = _read_balanced(text, cur)
                if arg is not None:
                    tag = 'cite' if cmd.startswith('cite') else 'ref'
                    out.append(f'[{tag}: {arg.strip()}]')
                    i = cur2
                    continue
            if cmd in ('begin', 'end'):
                env_arg, cur = _read_balanced(text, nxt)
                if env_arg is not None:
                    ename = env_arg.strip()
                    if cmd == 'begin' and ename in ('tabular', 'tabular*', 'tabularx', 'array', 'longtable'):
                        _, cur = _read_balanced(text, cur, '[', ']')
                        if ename in ('tabular*', 'tabularx'):
                            _, cur = _read_balanced(text, cur)
                        _, cur = _read_balanced(text, cur)
                    out.append('\n')
                    i = cur
                    continue
            if cmd in _UNWRAP_CMDS:
                if cmd == 'href':
                    url_arg, cur = _read_balanced(text, nxt)
                    txt_arg, cur2 = _read_balanced(text, cur)
                    if txt_arg is not None:
                        out.append(_strip_tex_markup(txt_arg))
                        i = cur2
                        continue
                arg, cur = _read_balanced(text, nxt)
                if arg is not None:
                    out.append(_strip_tex_markup(arg))
                    i = cur
                    continue
            if cmd == 'item':
                opt, cur = _read_balanced(text, nxt, '[', ']')
                out.append(f'\n- {opt}: ' if opt else '\n- ')
                i = cur
                continue
            if cmd == 'caption':
                arg, cur = _read_balanced(text, nxt)
                if arg is not None:
                    out.append(f'Caption: {_strip_tex_markup(arg)}\n')
                    i = cur
                    continue
            # Keep mathematical commands intact (e.g. \alpha, \sum, \mathbf{...})
            out.append('\\' + cmd)
            i = nxt
        elif ch in ('{', '}'):
            i += 1
        elif ch == '~':
            out.append(' ')
            i += 1
        else:
            out.append(ch)
            i += 1
    cleaned = ''.join(out)
    cleaned = re.sub(r'[ \t]+\n', '\n', cleaned)
    cleaned = re.sub(r'[ \t]{2,}', ' ', cleaned)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
    return cleaned.strip()


def _compress_table(env_body):
    """Retain table caption and top/highlighted rows while trimming oversized tabular bodies."""
    captions = []
    pos = 0
    while True:
        idx = env_body.find('\\caption', pos)
        if idx == -1:
            break
        cap, nxt = _read_balanced(env_body, idx + len('\\caption'))
        if cap:
            captions.append(_strip_tex_markup(cap))
            pos = nxt
        else:
            pos = idx + 8
    rows = [r.strip() for r in re.split(r'\\\\', env_body) if r.strip() and not r.strip().startswith('\\hline')]
    if len(rows) <= 20:
        return _strip_tex_markup(env_body)
    kept = []
    for idx, row in enumerate(rows):
        if idx < 4 or '\\textbf' in row or '\\underline' in row or idx == len(rows) - 1:
            kept.append(_strip_tex_markup(row))
        if len(kept) >= 14:
            break
    prefix = (' '.join(f'Table Caption: {c}' for c in captions) + '\n') if captions else ''
    return f'{prefix}' + '\n'.join(kept) + f'\n[... {len(rows) - len(kept)} table rows omitted ...]'


def _compress_proof(env_body):
    plain = _strip_tex_markup(env_body)
    words = plain.split()
    if len(words) <= 120:
        return plain
    sentences = re.split(r'(?<=[.!?])\s+', plain)
    head_words = ' '.join(sentences[:2]).split()[:50]
    head = ' '.join(head_words)
    return f'{head} [... proof omitted ({len(words)} words) ...]'


def _extract_preamble_metadata(preamble, entry_text=''):
    title = ''
    t_idx = preamble.find('\\title')
    if t_idx != -1:
        _, cur = _read_balanced(preamble, t_idx + 6, '[', ']')
        raw_t, _ = _read_balanced(preamble, cur)
        if raw_t:
            title = ' '.join(_strip_tex_markup(raw_t).split())

    venue = None
    m_acm = re.search(r'\\acmConference(?:\[([^\]]*)\])?\{([^}]*)\}', preamble)
    if m_acm:
        short_v = ' '.join((m_acm.group(1) or '').split()).strip()
        long_v = ' '.join((m_acm.group(2) or '').split()).strip()
        venue = (short_v if len(short_v) >= 2 else long_v)[:80] or None
    else:
        for pat, name in (
            (r'\\iclr\d*finalcopy|\biclr\b', 'ICLR'),
            (r'\\neurips\d*|\bnips\b', 'NeurIPS'),
            (r'\\icml\d*|\bicml\b', 'ICML'),
            (r'\\acl\d*|\bacl\b', 'ACL'),
            (r'\\emnlp\d*|\bemnlp\b', 'EMNLP'),
            (r'\\cvpr\d*|\bcvpr\b', 'CVPR'),
            (r'\\recsys\b|\bsigir\b|\bkdd\b|\bwww\b', 'ACM'),
        ):
            if re.search(pat, preamble, re.I):
                venue = name
                break

    year = None
    for ypat in (r'\\copyrightyear\{(\d{4})\}', r'\\acmYear\{(\d{4})\}', r'\\date\{([^}]*)\}'):
        m_ycmd = re.search(ypat, preamble)
        if m_ycmd:
            m_y = re.search(r'\b(199\d|20[0-3]\d)\b', m_ycmd.group(1))
            if m_y:
                year = int(m_y.group(1))
                break
    if year is None:
        m_y = re.search(r'\b(199\d|20[0-3]\d)\b', preamble[:3000])
        if m_y:
            year = int(m_y.group(1))

    # Restrict self-identification strictly to the main entry file (never sibling .bib citations).
    self_head = preamble[:4000] + '\n' + str(entry_text or '')[:4000]
    arxiv_id = None
    m_arx = re.search(r'(?:arXiv\s*:\s*|arxiv\.org/(?:abs|pdf)/)([0-9]{4}\.[0-9]{4,5}(?:v\d+)?|[a-z-]+/[0-9]{7}(?:v\d+)?)', self_head, re.I)
    if m_arx:
        arxiv_id = canonical_arxiv_id(m_arx.group(1))
    doi = None
    for m_doi in re.finditer(r'\b(10\.\d{4,9}/[^\s,;}\]>]+)', self_head):
        cand_doi = canonical_doi(m_doi.group(1))
        if cand_doi and not re.match(r'^10\.1145/(?:1122445\.1122456|nnnnnnn\.nnnnnnn)$', cand_doi, re.I):
            doi = cand_doi
            break
    return {'title': title, 'venue': venue, 'year': year, 'arxiv': arxiv_id, 'doi': doi}


def parse_bibtex_entries(bib_text):
    """Pure-stdlib balanced-brace BibTeX parser returning list of normalized citation dicts."""
    entries = []
    i = 0
    n = len(bib_text)
    while i < n:
        at = bib_text.find('@', i)
        if at == -1:
            break
        m = re.match(r'@([A-Za-z]+)\s*([{(])', bib_text[at:])
        if not m:
            i = at + 1
            continue
        etype = m.group(1).lower()
        open_ch = m.group(2)
        close_ch = '}' if open_ch == '{' else ')'
        body, nxt = _read_balanced(bib_text, at + len(m.group(0)) - 1, open_ch, close_ch)
        if body is None:
            i = at + 1
            continue
        i = nxt
        if etype in ('comment', 'preamble', 'string'):
            continue
        comma = body.find(',')
        if comma == -1:
            continue
        cite_key = body[:comma].strip()
        rest = body[comma + 1 :]
        fields = {}
        p = 0
        rn = len(rest)
        while p < rn:
            fm = re.match(r'[\s,]*([A-Za-z0-9_-]+)\s*=\s*', rest[p:])
            if not fm:
                break
            fname = fm.group(1).lower()
            vp = p + len(fm.group(0))
            val_parts = []
            while vp < rn:
                vp = _skip_ws(rest, vp)
                if vp >= rn:
                    break
                if rest[vp] == '{':
                    v, vp = _read_balanced(rest, vp, '{', '}')
                    if v is not None:
                        val_parts.append(v)
                elif rest[vp] == '"':
                    end_q = vp + 1
                    while end_q < rn:
                        if rest[end_q] == '\\':
                            end_q += 2
                            continue
                        if rest[end_q] == '"':
                            break
                        end_q += 1
                    val_parts.append(rest[vp + 1 : end_q])
                    vp = end_q + 1
                else:
                    vm = re.match(r'([^,#\s]+)', rest[vp:])
                    if not vm:
                        break
                    val_parts.append(vm.group(1))
                    vp += len(vm.group(0))
                vp = _skip_ws(rest, vp)
                if vp < rn and rest[vp] == '#':
                    vp += 1
                    continue
                break
            fields[fname] = ' '.join(_strip_tex_markup(' '.join(val_parts)).split())
            p = vp
        year = None
        if fields.get('year'):
            ym = re.search(r'\b(19\d\d|20[0-3]\d)\b', fields['year'])
            if ym:
                year = int(ym.group(1))
        entries.append(
            {
                'key': cite_key,
                'type': etype,
                'title': fields.get('title', ''),
                'year': year,
                'venue': fields.get('booktitle') or fields.get('journal') or '',
                'arxiv': canonical_arxiv_id(fields.get('eprint') or fields.get('archiveprefix', '') + ':' + fields.get('eprint', '') or fields.get('url', '')),
                'doi': canonical_doi(fields.get('doi') or fields.get('url', '')),
                'abstract': fields.get('abstract', ''),
                'file': fields.get('file', ''),
            }
        )
    return entries


def _classify_section_role(heading):
    h = str(heading or '').lower()
    if any(k in h for k in ('abstract',)):
        return 'abstract'
    if any(k in h for k in ('introduction', 'overview', 'motivation')):
        return 'introduction'
    if any(k in h for k in ('related work', 'background', 'preliminar', 'literature')):
        return 'related_work'
    if any(k in h for k in ('limit', 'conclu', 'future', 'discussion', 'broader impact', 'ethic')):
        return 'conclusion_limitations'
    if any(k in h for k in ('experiment', 'evaluat', 'result', 'ablation', 'empirical', 'setup', 'analysis')):
        return 'experiments'
    if any(k in h for k in ('method', 'approach', 'model', 'framework', 'algorithm', 'problem', 'formulation', 'design', 'architecture', 'theory')):
        return 'method'
    return 'body'


def parse_latex_source(source_path):
    """Parse a LaTeX paper file/archive/directory into clean metadata, sections, citations, and redacted full_text."""
    files = load_paper_files(source_path)
    entry_file = select_main_tex(files)
    if not entry_file:
        raise ValueError(f'No .tex source files found in {source_path}')

    expanded = expand_tex_includes(files, entry_file)
    doc_marker = '\\begin{document}'
    pos_doc = expanded.find(doc_marker)
    if pos_doc != -1:
        preamble = expanded[:pos_doc]
        end_doc = expanded.find('\\end{document}', pos_doc + len(doc_marker))
        body = expanded[pos_doc + len(doc_marker) : end_doc if end_doc != -1 else len(expanded)]
    else:
        preamble = expanded[:2500]
        body = expanded

    meta = _extract_preamble_metadata(preamble, entry_text=files.get(entry_file, ''))
    macros = extract_preamble_macros(preamble)
    body = expand_macros(body, macros)
    if not meta['title']:
        t_idx = body.find('\\title')
        if t_idx != -1:
            _, cur = _read_balanced(body, t_idx + 6, '[', ']')
            raw_t, _ = _read_balanced(body, cur)
            if raw_t:
                meta['title'] = ' '.join(_strip_tex_markup(raw_t).split())

    # Collect cited identifiers from .bib and .bbl files
    cited_ids = set()
    for fname, content in files.items():
        if fname.lower().endswith('.bib'):
            for be in parse_bibtex_entries(content):
                if be.get('arxiv'):
                    cited_ids.add(f'arxiv:{be["arxiv"]}')
                if be.get('doi'):
                    cited_ids.add(f'doi:{be["doi"]}')
                if be.get('title'):
                    norm_t = re.sub(r'[^a-z0-9]', '', be['title'].lower())
                    if len(norm_t) >= 12:
                        cited_ids.add(f'title:{norm_t[:80]}')
        elif fname.lower().endswith('.bbl'):
            for m in re.finditer(r'(?:arxiv[:\s]+|arxiv\.org/(?:abs|pdf)/)([0-9]{4}\.[0-9]{4,5})', content, re.I):
                arx = canonical_arxiv_id(m.group(1))
                if arx:
                    cited_ids.add(f'arxiv:{arx}')
            for m in re.finditer(r'\b(10\.\d{4,9}/[^\s,;}\]>]+)', content):
                doi = canonical_doi(m.group(1))
                if doi:
                    cited_ids.add(f'doi:{doi}')

    # Extract abstract & split body into structural AST sections
    sections = []
    abstract_text = ''
    cur_heading = 'Preamble / Opening'
    cur_role = 'body'
    cur_chunks = []

    def _flush():
        nonlocal cur_chunks
        joined = _strip_tex_markup(''.join(cur_chunks))
        joined = strip_invisible_unicode(joined)
        if joined:
            sections.append({'heading': cur_heading, 'role': cur_role, 'text': redact_secrets(joined)})
        cur_chunks = []

    i = 0
    n = len(body)
    while i < n:
        if body[i] == '\\':
            cmd, nxt = _read_command_name(body, i)
            if cmd == 'begin':
                env_name, after_env = _read_balanced(body, nxt)
                if env_name is not None:
                    env_clean = env_name.strip()
                    env_inner, end_pos = _find_env_end(body, after_env, env_clean)
                    if env_clean in _DROP_ENVS:
                        i = end_pos
                        continue
                    if env_clean == 'abstract':
                        abs_clean = ' '.join(_strip_tex_markup(env_inner).split())
                        if abs_clean:
                            abstract_text = redact_secrets(strip_invisible_unicode(abs_clean))
                        i = end_pos
                        continue
                    if env_clean == 'proof':
                        cur_chunks.append('\n' + _compress_proof(env_inner) + '\n')
                        i = end_pos
                        continue
                    if env_clean in _TABLE_ENVS:
                        cur_chunks.append('\n' + _compress_table(env_inner) + '\n')
                        i = end_pos
                        continue
                    cur_chunks.append(env_inner)
                    i = end_pos
                    continue
            if cmd in _SECTION_CMDS:
                _, cur = _read_balanced(body, nxt, '[', ']')
                sec_title, after_sec = _read_balanced(body, cur)
                if sec_title is not None:
                    _flush()
                    cur_heading = ' '.join(_strip_tex_markup(sec_title).split()) or cmd
                    cur_role = _classify_section_role(cur_heading)
                    i = after_sec
                    continue
            if cmd == 'abstract':
                abs_arg, after_abs = _read_balanced(body, nxt)
                if abs_arg is not None:
                    abstract_text = redact_secrets(strip_invisible_unicode(' '.join(_strip_tex_markup(abs_arg).split())))
                    i = after_abs
                    continue
            if cmd == 'appendix':
                _flush()
                cur_heading = 'Appendix'
                cur_role = 'body'
                i = nxt
                continue
            cur_chunks.append(body[i:nxt])
            i = nxt
        else:
            cur_chunks.append(body[i])
            i += 1
    _flush()

    if abstract_text:
        sections.insert(0, {'heading': 'Abstract', 'role': 'abstract', 'text': abstract_text})

    full_parts = []
    if meta['title']:
        full_parts.append(f'# {meta["title"]}')
    for sec in sections:
        full_parts.append(f'## {sec["heading"]}\n{sec["text"]}')
    full_text = redact_secrets(strip_invisible_unicode('\n\n'.join(full_parts)))

    return {
        'entry_file': entry_file,
        'title': redact_secrets(strip_invisible_unicode(meta['title'])),
        'abstract': abstract_text,
        'year': meta['year'],
        'venue': meta['venue'],
        'arxiv': meta['arxiv'],
        'doi': meta['doi'],
        'sections': sections,
        'cited_identifiers': sorted(cited_ids),
        'full_text': full_text,
    }


__all__ = [
    'UnsafeArchiveError',
    'expand_macros',
    'expand_tex_includes',
    'extract_preamble_macros',
    'load_paper_files',
    'parse_bibtex_entries',
    'parse_latex_source',
    'select_main_tex',
    'strip_latex_comments',
]
