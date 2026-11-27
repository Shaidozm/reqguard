"""Анти-галлюцинационный слой: каждая цитата модели проверяется по исходному тексту.

Находка без подтверждённой цитаты не попадает в основной отчёт — она уходит
в приложение «Отклонённые находки». Так каждое нарушение в отчёте ссылается
на конкретную строку документа.
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

_TRANS = str.maketrans({
    "«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "'": '"', "’": '"',
    "–": "-", "—": "-", "−": "-", "ё": "е", "Ё": "Е", " ": " ",
})


def normalize(s: str) -> str:
    s = s.translate(_TRANS)
    s = re.sub(r"[*`_#>|]", " ", s)  # markdown-разметка и границы таблиц
    s = re.sub(r"\s+", " ", s)
    return s.strip().lower()


@dataclass
class Match:
    found: bool
    line_start: int = 0
    line_end: int = 0
    score: float = 0.0


class Grounder:
    def __init__(self, lines: list[str]):
        self.lines = lines
        parts, starts, pos = [], [], 0
        for ln in lines:
            n = normalize(ln)
            starts.append(pos)
            parts.append(n)
            pos += len(n) + 1
        self.starts = starts
        self.text = " ".join(parts)

    def _line_of(self, offset: int) -> int:
        return max(1, bisect.bisect_right(self.starts, offset))

    def _exact(self, q: str) -> Match | None:
        idx = self.text.find(q)
        if idx < 0:
            return None
        return Match(True, self._line_of(idx), self._line_of(idx + len(q) - 1), 1.0)

    def _fuzzy(self, q: str, threshold: float) -> Match | None:
        L = len(q)
        if L < 12 or L > 600:
            return None
        best, best_i = 0.0, -1
        # кандидаты — начала слов
        for m in re.finditer(r"(?:^| )(\S)", self.text):
            i = m.start(1)
            window = self.text[i : i + L]
            if window[:1] != q[:1] and window[1:3] != q[1:3]:
                continue
            r = SequenceMatcher(None, q, window, autojunk=False).ratio()
            if r > best:
                best, best_i = r, i
                if r > 0.97:
                    break
        if best >= threshold and best_i >= 0:
            return Match(True, self._line_of(best_i), self._line_of(best_i + L - 1), best)
        return None

    def locate(self, quote: str, threshold: float = 0.86) -> Match:
        if not quote or not quote.strip():
            return Match(False)
        pieces = [p for p in re.split(r"\.\.\.|…", quote) if len(normalize(p)) >= 6]
        if not pieces:
            pieces = [quote]
        found: list[Match] = []
        for p in pieces:
            q = normalize(p)
            m = self._exact(q) or self._fuzzy(q, threshold)
            if not m:
                return Match(False)
            found.append(m)
        return Match(
            True,
            min(m.line_start for m in found),
            max(m.line_end for m in found),
            min(m.score for m in found),
        )


def fmt_lines(a: int, b: int) -> str:
    return f"стр. {a}" if a == b else f"стр. {a}–{b}"
