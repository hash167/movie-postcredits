"""Keep extract articles and eggs on the target movie (aliases + remake year safe)."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, List, Optional, Sequence, Tuple

_STOP = {
    "the", "and", "for", "from", "with", "that", "this", "into", "over",
    "movie", "film", "a", "an", "of", "in", "on", "to", "at", "by",
}

# Franchise markers used only for legacy overview-only filtering OR for catching
# ungrounded LLM hallucinations that are absent from ALL fetched source articles.
_FOREIGN = (
    "superman",
    "peacemaker",
    "justice league",
    "justice gang",
    "hall of justice",
    "action comics",
    "batman",
    "wonder woman",
    "spider-man",
    "spiderman",
    "marvel cinematic",
    "star wars",
    "harry potter",
    "dceu",
    " mcu",
    "dcu",
)


def _fold(s: str) -> str:
    n = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in n if not unicodedata.combining(c)).lower()


def title_tokens(title: str) -> set[str]:
    folded = _fold(title)
    words = re.findall(r"[a-z0-9]+", folded)
    return {w for w in words if len(w) >= 3 and w not in _STOP}


def overview_tokens(overview: str) -> set[str]:
    """Distinctive overview words: names and uncommon tokens."""
    folded = _fold(overview)
    words = re.findall(r"[a-z0-9]+", folded)
    out = set()
    for w in words:
        if len(w) >= 4 and w not in _STOP:
            out.add(w)
    return out


def _remake_year_conflict(url: str, text_head: str, expected_year: Optional[int]) -> bool:
    """True when URL or headline explicitly pins a DIFFERENT remake year and never mentions expected_year."""
    if not expected_year:
        return False
    expected_strs = {str(expected_year), str(expected_year - 1), str(expected_year + 1)}
    head = f"{url}\n{text_head[:1500]}"
    if any(ys in head for ys in expected_strs):
        return False
    # Check URL slug years like /dune-1984-easter-eggs/ or (1984) in first 300 chars
    url_years = [int(y) for y in re.findall(r"(?:^|[^0-9])(19\d\d|20\d\d)(?:[^0-9]|$)", url)]
    # Ignore URL path publish dates like /2026/12/ — focus on slug-embedded years or headline (YYYY)
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    slug_years = [int(y) for y in re.findall(r"(?:^|[^0-9])(19\d\d|20\d\d)(?:[^0-9]|$)", slug)]
    title_years = [int(y) for y in re.findall(r"\((19\d\d|20\d\d)\)", text_head[:400])]
    explicit_years = slug_years or title_years
    if explicit_years and all(abs(y - expected_year) > 1 for y in explicit_years):
        return True
    return False


def _matches_title_variant(hay: str, candidate: str) -> bool:
    cand_l = _fold(candidate).strip()
    if not cand_l or len(cand_l) < 2:
        return False
    if cand_l in hay:
        return True
    toks = title_tokens(candidate)
    if toks and all(t in hay for t in toks):
        return True
    return False


def article_is_about_title(
    url: str,
    text: str,
    title: str,
    year: Optional[int] = None,
    imdb_id: Optional[str] = None,
    aliases: Optional[Sequence[str]] = None,
    director: Optional[str] = None,
    cast: Optional[Sequence[str]] = None,
) -> bool:
    """True when an article is genuinely about this movie (supports aliases & remake safety)."""
    head = (text or "")[:6000]
    hay = _fold(f"{url}\n{head}")

    if imdb_id and imdb_id.lower() in hay:
        return True

    # Reject articles clearly dedicated to a different-year remake
    if _remake_year_conflict(url, head, year):
        return False

    candidates = [title]
    for a in aliases or []:
        if a and a not in candidates:
            candidates.append(a)

    for cand in candidates:
        if _matches_title_variant(hay, cand):
            return True

    # Short subtitle/franchise match when paired with year + director/cast surname
    # e.g., "Doomsday Easter Eggs" with "Russo" or "Robert Downey" for "Avengers: Doomsday"
    if ":" in (title or ""):
        sub = title.split(":", 1)[1].strip()
        sub_toks = title_tokens(sub)
        if sub_toks and any(len(t) >= 5 for t in sub_toks) and all(t in hay for t in sub_toks):
            corroborators = []
            if director:
                for part in director.split(","):
                    surname = _fold(part.strip().split()[-1]) if part.strip() else ""
                    if len(surname) >= 4:
                        corroborators.append(surname)
            for actor in (cast or [])[:8]:
                surname = _fold(actor.strip().split()[-1]) if actor.strip() else ""
                if len(surname) >= 4:
                    corroborators.append(surname)
            if corroborators and any(c in hay for c in corroborators):
                return True

    return False


def filter_on_title_articles(
    articles: Sequence[Tuple[str, str]],
    title: str,
    year: Optional[int] = None,
    imdb_id: Optional[str] = None,
    aliases: Optional[Sequence[str]] = None,
    director: Optional[str] = None,
    cast: Optional[Sequence[str]] = None,
) -> List[Tuple[str, str]]:
    kept = []
    for url, text in articles:
        if article_is_about_title(
            url,
            text,
            title,
            year=year,
            imdb_id=imdb_id,
            aliases=aliases,
            director=director,
            cast=cast,
        ):
            kept.append((url, text))
        else:
            print(f"  skip off-title article: {url}", flush=True)
    return kept


def egg_fits_overview(detail: str, title: str, overview: str) -> bool:
    """Legacy overview-only filter used only when no source articles are available."""
    blob = _fold(detail)
    if not blob:
        return False
    ctx = _fold(f"{title} {overview}")
    for mark in _FOREIGN:
        if mark.strip() in blob and mark.strip() not in ctx:
            return False
    needles = title_tokens(title) | overview_tokens(overview)
    long = {t for t in needles if len(t) >= 4}
    if long and any(t in blob for t in long):
        return True
    if not any(mark.strip() in blob for mark in _FOREIGN):
        egg_names = {w for w in re.findall(r"[a-z0-9]+", blob) if len(w) >= 5 and w not in _STOP}
        if egg_names and long and not (egg_names & long):
            return False
        return True
    return False


def egg_has_ungrounded_foreign_franchise(
    detail: str,
    title: str,
    overview: str,
    corpus_folded: str,
    franchise: Optional[str] = None,
) -> Optional[str]:
    """Return offending foreign-franchise marker ONLY if absent from BOTH movie context AND source articles."""
    blob = _fold(detail)
    if not blob:
        return None
    allowed_ctx = _fold(f"{title} {overview} {franchise or ''}")
    for mark in _FOREIGN:
        m = mark.strip()
        if not m:
            continue
        if m in blob and m not in allowed_ctx and m not in corpus_folded:
            return m
    return None


def filter_eggs_to_overview(
    eggs: Iterable[Any],
    title: str,
    overview: str,
) -> List[Any]:
    kept: List[Any] = []
    for egg in eggs:
        if egg_fits_overview(egg.detail or "", title, overview):
            kept.append(egg)
        else:
            print(f"  drop off-overview egg: {(egg.detail or '')[:80]}", flush=True)
    return kept
