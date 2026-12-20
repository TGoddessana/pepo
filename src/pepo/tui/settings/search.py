"""Settings search, scored like orca's: the pane title 900/850/800, a setting's title 700/650/600,
its description 500/450/400, its keywords 300/250/200 (exact / prefix / substring); when the whole
query matches nothing, a multi-word query whose words all land in one entry scores 100; at most 50
results, one per title in a section.

tmp/orca/src/renderer/src/components/settings/search/settings-search.ts:15-37 (tiers), :95-125
(words), :189-250 (scoring); navigation/settings-search-results.ts:13-51 (results, limit 50).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import SearchEntry, SectionSpec

RESULT_LIMIT = 50  # orca settings-search-results.ts:13
NO_MATCH = 0
ALL_WORDS_SCORE = 100  # settings-search.ts:12, below every whole-query tier
ALL_WORDS_MAX_TOKENS = 8  # :13
PREFIX_MIN_LENGTH = 3  # :15, shorter tokens must equal a word ("on us" must not hit "status")
QUERY_MAX_BYTES = 2 * 1024  # :11

PANE = (900, 850, 800)
TITLE = (700, 650, 600)
DESCRIPTION = (500, 450, 400)
KEYWORD = (300, 250, 200)

_WORD = re.compile(r"[^\W_]+", re.UNICODE)
# Han / Kana / Hangul have no word spaces: those tokens match as substrings (settings-search.ts:24-33)
_UNSEGMENTED = re.compile(r"[ᄀ-ᇿ぀-ヿ㄰-㆏㐀-䶿一-鿿가-힯]")


def fold(value: str) -> str:
    """Lower case, and drop the combining dot a Turkish İ leaves (settings-search.ts:84-86)."""
    return value.lower().replace("̇", "")


def _words(folded: str) -> list[str]:
    return _WORD.findall(folded)


def _tier(query: str, value: str | None, tier: tuple[int, int, int]) -> int:
    if not value:
        return NO_MATCH
    if value == query:
        return tier[0]
    if value.startswith(query):
        return tier[1]
    if query in value:
        return tier[2]
    return NO_MATCH


def _all_words(query: str, fields: list[str]) -> bool:
    words = _words(query)
    if len(words) < 2:
        return False
    tokens = list(dict.fromkeys(words))
    if len(tokens) > ALL_WORDS_MAX_TOKENS:
        return False
    have = {w for f in fields for w in _words(f)}
    for tok in tokens:
        if _UNSEGMENTED.search(tok):
            if not any(tok in f for f in fields):
                return False
        elif len(tok) < PREFIX_MIN_LENGTH:
            if tok not in have:
                return False
        elif not any(w.startswith(tok) for w in have):
            return False
    return True


def score_entry(query: str, entry: SearchEntry, title_tier: tuple[int, int, int]) -> int:
    """`query` is already folded and stripped."""
    title = fold(entry.title) if entry.title else None
    description = fold(entry.description) if entry.description else None
    keywords = [fold(k) for k in entry.keywords]
    best = max(_tier(query, title, title_tier), _tier(query, description, DESCRIPTION))
    for k in keywords:
        best = max(best, _tier(query, k, KEYWORD))
    if best > NO_MATCH:
        return best
    fields = [f for f in (title, description, *keywords) if f]
    return ALL_WORDS_SCORE if _all_words(query, fields) else NO_MATCH


@dataclass(frozen=True)
class SearchResult:
    section: SectionSpec
    entry: SearchEntry
    is_pane: bool
    score: int

    @property
    def label(self) -> str:
        return self.section.title if self.is_pane else f"{self.section.title} › {self.entry.title}"


def normalize(query: str) -> str:
    return fold(query.strip())


def search(query: str, sections: list[SectionSpec]) -> list[SearchResult]:
    """Ranked results for a query ([] for an empty one). Sections that only show a stage
    (phase, no page) cannot be opened, so they are not found."""
    q = normalize(query)
    if not q or len(query.encode()) > QUERY_MAX_BYTES:
        return []
    found: list[tuple[int, int, SearchResult]] = []
    index = 0
    for spec in sections:
        if spec.factory is None:
            continue
        seen: set[str] = set()
        pane = SearchEntry(spec.title, spec.description)
        for i, entry in enumerate((pane, *spec.search)):
            if entry.title in seen:  # settings-search-results.ts:31-35
                continue
            seen.add(entry.title)
            score = score_entry(q, entry, PANE if i == 0 else TITLE)
            if score > NO_MATCH:
                found.append((-score, index, SearchResult(spec, entry, i == 0, score)))
            index += 1
    found.sort(key=lambda r: (r[0], r[1]))
    return [r for _, _, r in found[:RESULT_LIMIT]]
