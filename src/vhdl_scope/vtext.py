"""Pieces of VHDL source text.

GHDL's syntax tree records where a construct starts, not where it ends, and does not keep
the text of an expression. What the index shows as written (a condition, the actual of a
port, a constant right-hand side) is cut from the source with a small scanner that knows
parentheses, strings, character literals and comments.
"""

from __future__ import annotations

import re

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def scan(text: str, pos: int, stops: tuple[str, ...], limit: int = 4000) -> tuple[str, str, int]:
    """Text from pos up to the first stop token outside parentheses.

    A stop is a word (matched as a whole word, any case) or punctuation. An unbalanced
    `)` also stops. Returns (text, the stop found or '', position after the text)."""
    words = {s for s in stops if s[0].isalpha()}
    puncts = sorted((s for s in stops if not s[0].isalpha()), key=len, reverse=True)
    depth = 0
    i, n = pos, min(len(text), pos + limit)
    while i < n:
        c = text[i]
        if c == "-" and text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == '"':
            j = text.find('"', i + 1)
            i = n if j < 0 else j + 1
            continue
        if c == "'" and i + 2 < len(text) and text[i + 2] == "'":
            i += 3
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            if depth == 0:
                return text[pos:i], ")", i
            depth -= 1
        elif depth == 0:
            for p in puncts:
                if text.startswith(p, i):
                    return text[pos:i], p, i
            if c.isalpha() or c == "_":
                m = _WORD.match(text, i)
                w = m.group(0)
                if w.lower() in words:
                    return text[pos:i], w.lower(), i
                i = m.end()
                continue
        elif c.isalpha() or c == "_":
            i = _WORD.match(text, i).end()
            continue
        i += 1
    return text[pos:i], "", i


def squash(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def strip_comments(text: str) -> str:
    return re.sub(r"--[^\n]*", "", text)


def after_word(text: str, word: str) -> str:
    """What follows the first whole word `word` (any case); the text itself if absent."""
    m = re.search(rf"\b{word}\b", text, re.IGNORECASE)
    return text[m.end():] if m else text


def clean(text: str, limit: int = 160) -> str:
    return squash(strip_comments(text), limit)
