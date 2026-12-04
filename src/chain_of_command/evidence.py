"""Evidence: the documents claims may cite, and the deterministic check that a quote really is in them."""

from __future__ import annotations

import re
import unicodedata
from typing import Protocol

from .models import Document

_WS = re.compile(r"\s+")
_TRANS = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "})

MIN_QUOTE_CHARS = 8


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_TRANS).lower()
    return _WS.sub(" ", text).strip()


class SearchProvider(Protocol):
    """Plug a web search in here (Tavily, Brave, Bing, an internal index...). Results become citable documents."""

    async def search(self, query: str, max_results: int = 3) -> list[Document]: ...


class EvidenceStore:
    def __init__(self, documents: list[Document] | None = None):
        self._docs: dict[str, Document] = {}
        self._norm: dict[str, str] = {}
        for d in documents or []:
            self.add(d)

    def add(self, doc: Document) -> None:
        self._docs[doc.id] = doc
        self._norm[doc.id] = normalize(doc.text)

    def get(self, doc_id: str) -> Document | None:
        return self._docs.get(doc_id)

    def all(self) -> list[Document]:
        return list(self._docs.values())

    def subset(self, ids: list[str]) -> list[Document]:
        if not ids:
            return self.all()
        chosen = [self._docs[i] for i in ids if i in self._docs]
        # user answers are always visible to every worker
        chosen += [d for d in self._docs.values() if d.kind == "user_answer" and d.id not in ids]
        return chosen

    def quote_found(self, doc_id: str, quote: str) -> bool:
        """True when the quote appears verbatim (after normalising case, spacing and typographic quotes)."""
        hay = self._norm.get(doc_id)
        if hay is None:
            return False
        q = normalize(quote).strip(" .,;:")
        if len(q) < MIN_QUOTE_CHARS:
            return False
        return q in hay
