"""Colours and symbols of the terminal view. Light on purpose: `coc help` and the tables import it at startup."""

from __future__ import annotations

from typing import Any

ACCENT = "#8b7cff"
OK = "green"
BAD = "red"
WARN = "yellow"

# Symbols, with ASCII stand-ins for consoles that cannot encode them (legacy Windows code pages, some pipes).
SYMBOLS = {"ok": "✓", "bad": "✗", "warn": "⚠", "skip": "○", "redo": "↺", "msg": "✉", "web": "↗", "dot": "•",
           "stop": "■", "arrow": "→", "prompt": "›", "sep": "·", "q": "?"}
ASCII = {"ok": "+", "bad": "x", "warn": "!", "skip": "o", "redo": "~", "msg": "@", "web": ">", "dot": "*",
         "stop": "#", "arrow": "->", "prompt": ">", "sep": "|", "q": "?"}


def symbols_for(console: Any) -> dict[str, str]:
    try:
        "".join(SYMBOLS.values()).encode(console.encoding or "ascii")
        return SYMBOLS
    except (UnicodeEncodeError, LookupError):
        return ASCII
