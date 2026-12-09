"""Web search providers. A worker asks for a search; each result becomes a citable `web` document, so claims
built on it go through the same verbatim quote check and evidence review as the caller's documents.

- TavilySearch, BraveSearch: real providers (API key from the environment).
- StaticSearch: canned pages, for tests and `coc demo --search`.

Providers return documents with an empty id; the orchestrator assigns ids (web1, web2 ...).
Any object with `async def search(query, max_results) -> list[Document]` works (see evidence.SearchProvider).
"""

from __future__ import annotations

import html
import os
import re

import httpx2

from .config import SearchConfig
from .evidence import SearchProvider, normalize
from .models import Document

MAX_TEXT_CHARS = 4000  # per result; snippets are short, this only guards against huge pages

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")

DEFAULT_KEY_ENV = {"tavily": "TAVILY_API_KEY", "brave": "BRAVE_API_KEY"}


def clean_text(text: object) -> str:
    """Plain text from a snippet: tags removed (Brave marks matches with <strong>), entities decoded, spacing collapsed."""
    s = html.unescape(_TAG.sub("", str(text or "")))
    return _WS.sub(" ", s).strip()[:MAX_TEXT_CHARS]


def _doc(query: str, title: object, url: object, text: str) -> Document:
    return Document(id="", title=clean_text(title)[:200], text=text, kind="web", url=str(url) if url else None, query=query)


class TavilySearch:
    URL = "https://api.tavily.com/search"

    def __init__(self, api_key: str, timeout: float = 20, transport: httpx2.AsyncBaseTransport | None = None):
        self._key = api_key
        self._timeout = timeout
        self._transport = transport

    async def search(self, query: str, max_results: int = 3) -> list[Document]:
        # include_answer stays off: Tavily's answer is model-written, not a source anyone can quote.
        body = {"query": query, "max_results": max_results, "search_depth": "basic", "include_answer": False}
        async with httpx2.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            r = await client.post(self.URL, json=body, headers={"Authorization": f"Bearer {self._key}"})
            r.raise_for_status()
            data = r.json()
        out = []
        for item in (data.get("results") or [])[:max_results]:
            if isinstance(item, dict) and (text := clean_text(item.get("content"))):
                out.append(_doc(query, item.get("title"), item.get("url"), text))
        return out


class BraveSearch:
    URL = "https://api.search.brave.com/res/v1/web/search"

    def __init__(self, api_key: str, timeout: float = 20, transport: httpx2.AsyncBaseTransport | None = None):
        self._key = api_key
        self._timeout = timeout
        self._transport = transport

    async def search(self, query: str, max_results: int = 3) -> list[Document]:
        headers = {"X-Subscription-Token": self._key, "Accept": "application/json"}
        async with httpx2.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            r = await client.get(self.URL, params={"q": query, "count": max_results}, headers=headers)
            r.raise_for_status()
            data = r.json()
        out = []
        for item in ((data.get("web") or {}).get("results") or [])[:max_results]:
            if not isinstance(item, dict):
                continue
            parts = [item.get("description"), *(item.get("extra_snippets") or [])]
            text = " ".join(t for t in (clean_text(p) for p in parts) if t)
            if text:
                out.append(_doc(query, item.get("title"), item.get("url"), text))
        return out


class StaticSearch:
    """Offline provider. `pages` maps keywords to documents; a page matches when all its keywords appear in the query."""

    def __init__(self, pages: dict[str, list[Document]]):
        self.pages = pages
        self.queries: list[str] = []

    async def search(self, query: str, max_results: int = 3) -> list[Document]:
        self.queries.append(query)
        q = normalize(query)
        hits: list[Document] = []
        for keys, docs in self.pages.items():
            if all(k in q for k in normalize(keys).split()):
                hits += [d.model_copy(update={"query": query}) for d in docs]
        return hits[:max_results]


def make_search(cfg: SearchConfig) -> SearchProvider | None:
    """The configured provider, or None when search is off. A configured provider without its key is an error,
    not a silent fallback, so a misconfigured server fails at startup instead of quietly never searching."""
    if cfg.provider == "none":
        return None
    env = cfg.api_key_env or DEFAULT_KEY_ENV[cfg.provider]
    key = os.environ.get(env, "").strip()
    if not key:
        raise ValueError(f"search.provider is {cfg.provider!r} but ${env} is not set")
    cls = TavilySearch if cfg.provider == "tavily" else BraveSearch
    return cls(key, timeout=cfg.timeout_s)
