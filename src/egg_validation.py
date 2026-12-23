"""Validate LLM-extracted easter eggs before upsert/serve.

Check order (first failure drops the egg):
1. Non-empty detail
2. Source-grounded foreign-franchise guard (drops ungrounded cross-franchise hallucinations
   while preserving genuine references present in fetched on-topic articles)
3. Cast grounding — multi-role & source-aware actor<->character verification vs TMDB+Wikipedia credits
4. Evidence-quote / source grounding — verifies verbatim evidence_quote or distinctive content
   tokens against the cited source article(s), strips unsupported significance fluff
5. Prefer real easter eggs over bare plot/character bios
6. Cross-source deduplication & confidence promotion when corroborated
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src.insight_filters import (
    _fold,
    egg_fits_overview,
    egg_has_ungrounded_foreign_franchise,
)

_STOP = {
    "the", "and", "for", "from", "with", "that", "this", "into", "over",
    "movie", "film", "a", "an", "of", "in", "on", "to", "at", "by", "is",
    "as", "his", "her", "their", "who", "was", "are", "been", "being",
    "character", "appears", "plays", "role", "scene", "after", "before",
    "about", "when", "where", "which", "while", "during", "between",
    "also", "they", "them", "that", "from", "into", "more", "most",
    "very", "some", "such", "than", "then", "there", "these", "those",
}

_EGG_MARKERS = (
    "easter egg",
    "cameo",
    "reference",
    "refers to",
    "nod to",
    "nods to",
    "homage",
    "hidden",
    "blink",
    "post-credit",
    "post credit",
    "mid-credit",
    "mid credit",
    "after the credits",
    "during the credits",
    "background",
    "poster",
    "prop ",
    " prop",
    "easter",
    "cameos",
    "callback",
    "payoff",
    "foreshadow",
    "tribute",
    "dedication",
    "soundtrack",
    "costume",
    "motif",
    "symbol",
    "archive footage",
)

_SIGNIFICANCE_FLUFF = (
    "aquaman",
    "guardians of the galaxy",
    "guardian of the galaxy",
    "justice league",
    "dceu",
    " mcu",
    "marvel cinematic",
    "star wars",
    "harry potter",
)

_NAME = r"[A-Z][A-Za-z0-9.-]+(?:\s+[A-Z][A-Za-z0-9.-]+){0,3}"

_ACTOR_CHAR_PATTERNS = [
    # Jason Momoa's character, James / Jason Momoa’s character James
    re.compile(
        rf"(?P<actor>{_NAME})(?:'s|’s)\s+character(?:,)?\s+(?P<char>{_NAME})",
        re.I,
    ),
    # Jason Momoa as Jonny Hale / plays / portrays
    re.compile(
        rf"(?P<actor>{_NAME})\s+(?:as|plays|portraying|portrays|playing)\s+(?P<char>{_NAME})",
        re.I,
    ),
]


@dataclass
class CastMember:
    actor: str
    character: str
    actor_fold: str = ""
    character_fold: str = ""
    character_tokens: Tuple[str, ...] = ()

    def __post_init__(self):
        self.actor_fold = _fold(self.actor)
        self.character_fold = _fold(self.character)
        toks = tuple(
            t for t in re.findall(r"[a-z0-9]+", self.character_fold)
            if len(t) >= 3 and t not in _STOP
        )
        self.character_tokens = toks


@dataclass
class ValidationResult:
    kept: List[Any] = field(default_factory=list)
    dropped: List[Tuple[Any, str]] = field(default_factory=list)
    corrected: List[Tuple[Any, str]] = field(default_factory=list)


def cast_from_tmdb(credits_cast: Sequence[Dict[str, Any]]) -> List[CastMember]:
    out: List[CastMember] = []
    seen = set()
    for row in credits_cast or []:
        actor = (row.get("name") or "").strip()
        character = (row.get("character") or "").strip()
        if not actor:
            continue
        character = re.sub(r"\s*\([^)]*\)\s*", " ", character).strip()
        # Split multi-role slash strings (e.g. "Victor von Doom / Doctor Doom")
        roles = [r.strip() for r in re.split(r"\s*/\s*|\s*;\s*", character) if r.strip()] or [character]
        for role in roles:
            key = (_fold(actor), _fold(role))
            if key in seen:
                continue
            seen.add(key)
            out.append(CastMember(actor=actor, character=role))
    return out


def _name_in_text(name_fold: str, blob: str) -> bool:
    if not name_fold or len(name_fold) < 3:
        return False
    return f" {name_fold} " in f" {blob} " or blob.startswith(name_fold + " ") or blob.endswith(" " + name_fold)


def _find_cast_mentions(detail: str, cast: Sequence[CastMember]) -> Tuple[List[CastMember], List[CastMember]]:
    """Return (actors mentioned, characters mentioned) from cast list."""
    blob = _fold(detail)
    actors: List[CastMember] = []
    chars: List[CastMember] = []
    for m in cast:
        if _name_in_text(m.actor_fold, blob):
            actors.append(m)
        if m.character_fold and _name_in_text(m.character_fold, blob):
            chars.append(m)
        else:
            for tok in m.character_tokens:
                if len(tok) >= 4 and _name_in_text(tok, blob):
                    chars.append(m)
                    break

    def uniq(items: List[CastMember]) -> List[CastMember]:
        seen = set()
        out = []
        for i in items:
            key = (i.actor_fold, i.character_fold)
            if key in seen:
                continue
            seen.add(key)
            out.append(i)
        return out

    return uniq(actors), uniq(chars)


def _explicit_actor_char_pairs(detail: str) -> List[Tuple[str, str]]:
    pairs = []
    for pat in _ACTOR_CHAR_PATTERNS:
        for m in pat.finditer(detail or ""):
            actor = (m.group("actor") or "").strip()
            char = (m.group("char") or "").strip()
            char = re.sub(r"[,:;].*$", "", char).strip()
            if actor and char:
                pairs.append((actor, char))
    return pairs


def _char_matches_member(char_name: str, member: CastMember) -> bool:
    cf = _fold(char_name)
    if not cf:
        return False
    if cf == member.character_fold or member.character_fold.startswith(cf + " ") or cf.startswith(member.character_fold + " "):
        return True
    toks = [t for t in re.findall(r"[a-z0-9]+", cf) if len(t) >= 3 and t not in _STOP]
    if not toks:
        return False
    return all(t in member.character_fold for t in toks) and any(len(t) >= 4 for t in toks)


def _actor_matches_member(actor_name: str, member: CastMember) -> bool:
    af = _fold(actor_name)
    return bool(af) and (af == member.actor_fold or member.actor_fold.endswith(" " + af) or af in member.actor_fold.split())


def _pair_supported_in_corpus(actor_name: str, char_name: str, corpus_folded: str) -> bool:
    """True if the exact actor + past/meta character pairing appears close together in source text."""
    if not corpus_folded:
        return False
    af = _fold(actor_name)
    cf = _fold(char_name)
    if not af or not cf:
        return False
    # Check if an explicit "actor ... char" window appears in the article itself
    a_last = af.split()[-1]
    c_toks = [t for t in re.findall(r"[a-z0-9]+", cf) if len(t) >= 4 and t not in _STOP]
    if len(a_last) < 3 or not c_toks:
        return False
    for m in re.finditer(re.escape(a_last), corpus_folded):
        window = corpus_folded[max(0, m.start() - 120): m.end() + 160]
        if all(t in window for t in c_toks):
            return True
    return False


def check_cast_grounding(
    detail: str,
    cast: Sequence[CastMember],
    *,
    corpus_folded: str = "",
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Return (ok, reason_if_fail, corrected_detail_or_None).

    Supports multi-role actors (all roles for an actor are checked before rejecting)
    and explicitly sourced meta-references to an actor's past roles (when the claimed
    character does NOT belong to a different cast member in this film).
    """
    if not cast or not detail:
        return True, None, None

    explicit = _explicit_actor_char_pairs(detail)
    if explicit:
        for actor_name, char_name in explicit:
            actor_mems = [m for m in cast if _actor_matches_member(actor_name, m)]
            if not actor_mems:
                continue  # unknown/uncredited cameo actor; don't fail solely on that
            if any(_char_matches_member(char_name, m) for m in actor_mems):
                continue  # matches one of this actor's roles!
            # Check if the claimed character actually belongs to a DIFFERENT actor in this film
            other_owner = next(
                (
                    m for m in cast
                    if m.actor_fold not in {a.actor_fold for a in actor_mems}
                    and _char_matches_member(char_name, m)
                ),
                None,
            )
            if other_owner is None and corpus_folded and _pair_supported_in_corpus(actor_name, char_name, corpus_folded):
                # Meta-reference to an actor's past/external role explicitly stated in source
                continue
            real = " / ".join(dict.fromkeys(m.character for m in actor_mems if m.character)) or "?"
            return False, f"cast mismatch: {actor_name} ≠ {char_name} (TMDB: {real})", None
        return True, None, None

    # Implicit: egg mentions both an actor and a character that belong to different people
    actors, chars = _find_cast_mentions(detail, cast)
    if actors and chars:
        detail_f = _fold(detail)
        # Group all character tokens belonging to each mentioned actor
        actor_all_tokens: Dict[str, set] = {}
        for m in cast:
            actor_all_tokens.setdefault(m.actor_fold, set()).update(m.character_tokens)

        for a in actors:
            a_toks = actor_all_tokens.get(a.actor_fold, set())
            a_char_mentioned = any(
                _name_in_text(tok, detail_f) for tok in a_toks if len(tok) >= 4
            )
            for c in chars:
                if a.actor_fold == c.actor_fold:
                    continue
                if any(_name_in_text(tok, detail_f) for tok in c.character_tokens if len(tok) >= 4):
                    if not a_char_mentioned:
                        # Allow if the source explicitly discusses actor A interacting with/referencing character C
                        if corpus_folded and _pair_supported_in_corpus(a.actor, c.character, corpus_folded):
                            # Still block obvious possessive swaps ("Actor A's character, Char C") — caught above
                            if not re.search(r"\bcharacter\b|\bplays\b|\bportrays\b", detail_f):
                                continue
                        return (
                            False,
                            f"cast swap smell: {a.actor} with {c.character} "
                            f"(TMDB: {a.actor}→{a.character})",
                            None,
                        )
    return True, None, None


def _content_tokens(text: str) -> set[str]:
    return {
        t for t in re.findall(r"[a-z0-9]+", _fold(text or ""))
        if len(t) >= 4 and t not in _STOP
    }


def _quote_matches_text(quote: str, source_text: str) -> bool:
    """True if an evidence_quote appears (exact or >=70% window recall) inside source_text."""
    q_norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", _fold(quote))).strip()
    if len(q_norm) < 12:
        return False
    s_norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", _fold(source_text))).strip()
    if q_norm in s_norm:
        return True
    q_toks = [t for t in q_norm.split() if len(t) >= 4 and t not in _STOP]
    if len(q_toks) < 3:
        return False
    # Check sliding token windows of size ~2x quote length in source
    s_words = s_norm.split()
    if not s_words:
        return False
    q_set = set(q_toks)
    # Fast anchor check: require >=70% of quote content tokens present in corpus first
    s_set = set(s_words)
    if len(q_set & s_set) / len(q_set) < 0.70:
        return False
    win = max(len(q_norm.split()) * 2, 20)
    step = max(1, win // 3)
    for i in range(0, len(s_words), step):
        chunk = set(s_words[i: i + win])
        if len(q_set & chunk) / len(q_set) >= 0.70:
            return True
    return False


def check_source_grounding(
    detail: str,
    significance: str,
    articles: Sequence[Tuple[str, str]],
    *,
    evidence_quote: Optional[str] = None,
    preferred_url: Optional[str] = None,
) -> Tuple[bool, Optional[str], str, Optional[str]]:
    """Return (ok, reason, cleaned_significance, matched_source_url)."""
    if not articles:
        return False, "no articles to ground against", "", None

    corpus = "\n".join(t for _, t in articles)
    corpus_f = _fold(corpus)
    corpus_toks = _content_tokens(corpus)

    detail_toks = _content_tokens(detail)
    if not detail_toks:
        return False, "empty detail tokens", "", None

    detail_f = _fold(detail)
    for mark in _SIGNIFICANCE_FLUFF:
        m = mark.strip()
        if m and m in detail_f and m not in corpus_f:
            return False, f"unsupported franchise claim in detail ({m})", "", None

    # 1. Check verbatim evidence_quote first (best grounding signal when LLM paraphrases cleanly)
    quote_verified_url: Optional[str] = None
    if evidence_quote:
        # Check preferred cited source first, then all articles
        ordered = list(articles)
        if preferred_url:
            ordered.sort(key=lambda pair: 0 if pair[0] == preferred_url else 1)
        for u, txt in ordered:
            if _quote_matches_text(evidence_quote, txt):
                quote_verified_url = u
                break

    # 2. Token overlap grounding
    overlap = detail_toks & corpus_toks
    substring_hits = sum(1 for t in detail_toks if t in corpus_f)
    support = max(len(overlap), substring_hits)
    ratio = support / max(len(detail_toks), 1)

    if quote_verified_url:
        # Quote verified verbatim in source; still require minimal topical overlap (2 tokens)
        if support < 2:
            return False, f"detail disconnected from cited quote ({support}/{len(detail_toks)})", "", None
    else:
        need = max(3, min(5, (len(detail_toks) + 1) // 2))
        min_ratio = 0.38 if support >= 5 else 0.45
        if support < need or ratio < min_ratio:
            return False, f"detail not grounded in articles ({support}/{len(detail_toks)} tokens)", "", None

    # Significance fluff: drop unsupported franchise nods
    sig = (significance or "").strip()
    sig_f = _fold(sig)
    if sig and any(mark.strip() in sig_f for mark in _SIGNIFICANCE_FLUFF):
        if not any(mark.strip() in corpus_f for mark in _SIGNIFICANCE_FLUFF if mark.strip() in sig_f):
            sig = ""

    if sig:
        sig_toks = _content_tokens(sig) - detail_toks
        if sig_toks and not (sig_toks & corpus_toks):
            if len(sig_toks - corpus_toks) >= max(2, len(sig_toks) // 2):
                sig = ""

    # Pick best-matching source URL
    best_url = quote_verified_url
    if not best_url:
        best_score = -1
        for url, text in articles:
            score = len(detail_toks & _content_tokens(text))
            if preferred_url and url == preferred_url:
                score += 1
            if score > best_score:
                best_score = score
                best_url = url

    return True, None, sig, best_url


def looks_like_plot_bio(detail: str) -> bool:
    """True for bare character bios that are not framed as eggs."""
    blob = _fold(detail or "")
    if not blob:
        return True
    if any(m in blob for m in _EGG_MARKERS):
        return False
    bioish = bool(
        re.search(
            r"\bcharacter\b.*\bis (a|an|the)\b|\bplays\b.*\bis (a|an|the)\b|"
            r"\bportrays\b|\bis a (us )?navy seal\b|\bis a suspended\b|"
            r"\bhalf-?brothers?\b.*\breunite\b",
            blob,
        )
    )
    return bioish


def deduplicate_eggs(eggs: Sequence[Any]) -> List[Any]:
    """Merge near-duplicate easter eggs across sources and boost corroborated confidence."""
    kept: List[Any] = []
    kept_tokens: List[set] = []

    for egg in eggs:
        detail = (getattr(egg, "detail", None) or "").strip()
        toks = _content_tokens(detail)
        if not toks:
            continue
        merged = False
        for idx, existing_toks in enumerate(kept_tokens):
            inter = len(toks & existing_toks)
            union = len(toks | existing_toks)
            smaller = min(len(toks), len(existing_toks))
            jaccard = inter / max(union, 1)
            contain = inter / max(smaller, 1)
            if jaccard >= 0.50 or (smaller >= 4 and contain >= 0.72):
                existing = kept[idx]
                # Promote confidence when corroborated by a different source URL
                u_new = getattr(egg, "source_url", None)
                u_old = getattr(existing, "source_url", None)
                if u_new and u_old and u_new != u_old:
                    try:
                        existing.confidence = "high"
                    except Exception:
                        pass
                # Keep the richer detail if new one is significantly more informative
                if len(detail) > len(getattr(existing, "detail", "") or "") + 30:
                    try:
                        existing.detail = detail
                    except Exception:
                        pass
                merged = True
                break
        if not merged:
            kept.append(egg)
            kept_tokens.append(toks)
    return kept


def validate_egg(
    egg: Any,
    *,
    title: str,
    overview: str,
    cast: Sequence[CastMember],
    articles: Sequence[Tuple[str, str]],
    prefer_eggs: bool = True,
    franchise: Optional[str] = None,
) -> Tuple[Optional[Any], Optional[str], bool]:
    """Validate one egg. Returns (egg_or_None, drop_reason, was_corrected)."""
    detail = (getattr(egg, "detail", None) or "").strip()
    significance = (getattr(egg, "significance", None) or "").strip()
    evidence_quote = (getattr(egg, "evidence_quote", None) or "").strip() or None
    preferred_url = (getattr(egg, "source_url", None) or "").strip() or None

    if not detail:
        return None, "empty detail", False

    corpus_folded = _fold("\n".join(t for _, t in articles)) if articles else ""

    if articles:
        # Source-grounded franchise check: only drop ungrounded foreign-franchise hallucinations
        bad_franchise = egg_has_ungrounded_foreign_franchise(
            detail, title, overview or "", corpus_folded, franchise=franchise
        )
        if bad_franchise:
            return None, f"ungrounded foreign franchise ({bad_franchise})", False
    else:
        if not egg_fits_overview(detail, title, overview or ""):
            return None, "overview/foreign-franchise filter", False

    ok, reason, corrected = check_cast_grounding(detail, cast, corpus_folded=corpus_folded)
    was_corrected = False
    if not ok:
        return None, reason or "cast grounding failed", False
    if corrected:
        detail = corrected
        was_corrected = True
        try:
            egg.detail = detail
        except Exception:
            pass

    ok, reason, cleaned_sig, source_url = check_source_grounding(
        detail,
        significance,
        articles,
        evidence_quote=evidence_quote,
        preferred_url=preferred_url,
    )
    if not ok:
        return None, reason or "source grounding failed", was_corrected

    if prefer_eggs and looks_like_plot_bio(detail):
        return None, "plot/character bio (not an easter egg)", was_corrected

    try:
        if cleaned_sig != significance:
            egg.significance = cleaned_sig
        if source_url and not getattr(egg, "source_url", None):
            egg.source_url = source_url
        if was_corrected:
            egg.detail = detail
    except Exception:
        pass

    return egg, None, was_corrected


def validate_eggs(
    eggs: Iterable[Any],
    *,
    title: str,
    overview: str,
    cast: Sequence[CastMember] | Sequence[Dict[str, Any]],
    articles: Sequence[Tuple[str, str]],
    prefer_eggs: bool = True,
    franchise: Optional[str] = None,
    deduplicate: bool = True,
) -> ValidationResult:
    if cast and isinstance(cast[0], dict):
        cast_members = cast_from_tmdb(cast)  # type: ignore[arg-type]
    else:
        cast_members = list(cast)  # type: ignore[arg-type]

    result = ValidationResult()
    for egg in eggs:
        kept, reason, corrected = validate_egg(
            egg,
            title=title,
            overview=overview,
            cast=cast_members,
            articles=articles,
            prefer_eggs=prefer_eggs,
            franchise=franchise,
        )
        if kept is None:
            result.dropped.append((egg, reason or "rejected"))
            print(f"  drop egg [{reason}]: {(getattr(egg, 'detail', '') or '')[:90]}", flush=True)
        else:
            result.kept.append(kept)
            if corrected:
                result.corrected.append((kept, "cast auto-corrected"))
                print(
                    f"  corrected cast in egg: {(getattr(kept, 'detail', '') or '')[:90]}",
                    flush=True,
                )
    if deduplicate and len(result.kept) > 1:
        result.kept = deduplicate_eggs(result.kept)
    return result
