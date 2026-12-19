"""Turn what the user names on the command line into documents: files, folders, glob patterns and stdin, in text,
Markdown, PDF or Word. Kept apart from the CLI so the localhost UI can reuse it."""

from __future__ import annotations

import glob
import sys
from pathlib import Path
from typing import TextIO

from .models import Document

TEXT_TYPES = {".md", ".markdown", ".txt", ".rst", ".csv", ".json"}
EXTRA_TYPES = {".pdf", ".docx"}  # need `pip install 'chain-of-command[docs]'`
SUPPORTED = sorted(TEXT_TYPES | EXTRA_TYPES)
INSTALL_DOCS = "pip install 'chain-of-command[docs]'"


class DocumentError(ValueError):
    """A document that cannot be read, with a hint on how to fix it."""

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


def _has_magic(spec: str) -> bool:
    return any(ch in spec for ch in "*?[")


def expand(specs: list[str]) -> tuple[list[Path | str], int]:
    """The files the specs name, in order, without duplicates: a file, every supported file in a folder (sorted by
    name, not recursive), the matches of a glob (expanded here, because Windows shells don't), or "-" for stdin.
    Returns the list and how many files in folders were skipped for an unsupported type."""
    out: list[Path | str] = []
    skipped = 0
    stdin_seen = False
    for spec in specs:
        if spec == "-":
            if stdin_seen:
                raise DocumentError("--doc - can be given only once", "stdin can be read once per run.")
            stdin_seen = True
            out.append("-")
            continue
        p = Path(spec).expanduser()
        if p.is_dir():
            files = sorted((f for f in p.iterdir() if f.is_file()), key=lambda f: f.name.lower())
            keep = [f for f in files if f.suffix.lower() in TEXT_TYPES | EXTRA_TYPES]
            skipped += len(files) - len(keep)
            if not keep:
                raise DocumentError(f"no supported documents in {spec}", f"Supported types: {', '.join(SUPPORTED)}.")
            out += keep
        elif p.is_file():
            out.append(p)
        elif _has_magic(spec):
            hits = sorted(Path(h) for h in glob.glob(str(p)) if Path(h).is_file())
            if not hits:
                raise DocumentError(f"no files match {spec}")
            out += hits
        else:
            raise DocumentError(f"document not found: {spec}")
    seen: set[Path | str] = set()
    unique = []
    for f in out:
        key = f if f == "-" else Path(f).resolve()
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique, skipped


def read_text(path: Path) -> str:
    """The text of one file, by type. Unknown types are refused rather than read as garbage."""
    kind = path.suffix.lower()
    if kind in TEXT_TYPES:
        return path.read_text(encoding="utf-8", errors="replace")
    if kind == ".pdf":
        return _pdf(path)
    if kind == ".docx":
        return _docx(path)
    raise DocumentError(f"cannot read {path.name}: unsupported type {kind or '(none)'}",
                        f"Supported types: {', '.join(SUPPORTED)}. Save it as text or Markdown first.")


def _pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise DocumentError(f"reading PDF ({path.name}) needs the docs extra", INSTALL_DOCS) from None
    try:
        reader = PdfReader(str(path))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
    except Exception as e:  # encrypted, damaged or not really a PDF
        raise DocumentError(f"cannot read {path.name}: {type(e).__name__}: {e}") from None
    text = "\n\n".join(p for p in pages if p)
    if not text.strip():
        raise DocumentError(f"{path.name} has no text layer (a scan?)",
                            "Run OCR on it first, or paste its text into a .md file.")
    return text


def _docx(path: Path) -> str:
    try:
        import docx
    except ImportError:
        raise DocumentError(f"reading Word files ({path.name}) needs the docs extra", INSTALL_DOCS) from None
    try:
        d = docx.Document(str(path))
    except Exception as e:
        raise DocumentError(f"cannot read {path.name}: {type(e).__name__}: {e}") from None
    parts = [p.text for p in d.paragraphs]
    for table in d.tables:  # tables hold much of a typical business document
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    return "\n".join(parts)


def read_documents(specs: list[str], stdin: TextIO | None = None) -> tuple[list[Document], int]:
    """Documents for the given --doc specs, with unique ids, plus the number of skipped files (see `expand`)."""
    files, skipped = expand(specs)
    docs: list[Document] = []
    for f in files:
        if f == "-":
            text, stem, title = (stdin or sys.stdin).read(), "stdin", "stdin"
        else:
            text, stem, title = read_text(f), f.stem, f.name
        if not text.strip():
            raise DocumentError(f"document is empty: {title}")
        doc_id, n = stem, 2
        while any(d.id == doc_id for d in docs):  # two files with the same name in different folders
            doc_id, n = f"{stem}-{n}", n + 1
        docs.append(Document(id=doc_id, title=title, text=text))
    return docs, skipped
