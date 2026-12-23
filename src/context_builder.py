"""Heading-aware section chunking, density ranking, and LLM context assembly.

Sized for a 64 GB CPU Linux Ollama host (num_ctx=24576), selecting the highest-
signal sections across up to 7 diverse sources (~28K chars total) while keeping
each source indexed by a short integer [S1]..[S7] for exact citation mapping.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.sources.article_fetcher import FetchedArticle
from src.sources.post_credits_specialists import SpecialistVerdict
from src.sources.wiki_client import WikiContext

_POSITIVE_MARKERS = (
    ("easter egg", 10),
    ("post-credit", 10),
    ("post credit", 10),
    ("mid-credit", 10),
    ("mid credit", 10),
    ("after the credits", 10),
    ("during the credits", 9),
    ("stinger", 9),
    ("cameo", 8),
    ("hidden detail", 8),
    ("blink and you", 7),
    ("blink-and-you", 7),
    ("homage", 7),
    ("callback", 7),
    ("nod to", 6),
    ("nods to", 6),
    ("tribute", 6),
    ("dedication", 6),
    ("reference", 5),
    ("comic book", 5),
    ("comics", 4),
    ("novel", 4),
    ("book", 3),
    ("costume", 5),
    ("motif", 5),
    ("symbolism", 5),
    ("soundtrack", 5),
    ("song", 3),
    ("prop", 4),
    ("background", 4),
    ("foreshadow", 5),
    ("sequel", 4),
    ("variant", 4),
    ("archive footage", 5),
)

_NEGATIVE_MARKERS = (
    ("how to watch", -12),
    ("where to stream", -12),
    ("streaming release date", -10),
    ("subscribe to our newsletter", -15),
    ("join our community", -15),
    ("affiliate commission", -15),
    ("privacy policy", -15),
    ("terms and conditions", -15),
    ("box office", -6),
    ("presale", -8),
    ("ticket sale", -10),
    ("read our review", -8),
    ("latest videos", -10),
    ("you may like", -10),
)


@dataclass
class ContextPacket:
    prompt_context: str
    source_map: Dict[int, str] = field(default_factory=dict)
    source_texts: Dict[int, str] = field(default_factory=dict)
    articles_for_validation: List[Tuple[str, str]] = field(default_factory=list)


def split_markdown_sections(text: str, max_chunk_chars: int = 1600) -> List[Tuple[str, str]]:
    """Split cleaned Markdown into (heading, body) sections, chunking long blocks."""
    if not text:
        return []
    lines = text.splitlines()
    raw_sections: List[Tuple[str, List[str]]] = []
    current_h = "Intro"
    buf: List[str] = []

    for line in lines:
        s = line.strip()
        if not s:
            if buf and buf[-1] != "":
                buf.append("")
            continue
        if re.match(r"^#{1,4}\s+", s):
            if buf:
                raw_sections.append((current_h, buf))
                buf = []
            current_h = re.sub(r"^#{1,4}\s+", "", s).strip()
        else:
            buf.append(s)
    if buf:
        raw_sections.append((current_h, buf))

    chunks: List[Tuple[str, str]] = []
    for heading, body_lines in raw_sections:
        body = "\n".join(body_lines).strip()
        if len(body) < 40:
            continue
        if len(body) <= max_chunk_chars:
            chunks.append((heading, body))
            continue
        # Split oversized section on paragraph boundaries
        paras = [p.strip() for p in re.split(r"\n{2,}", body) if p.strip()]
        cur = ""
        part = 1
        for p in paras:
            if cur and len(cur) + len(p) + 2 > max_chunk_chars:
                chunks.append((f"{heading} (part {part})", cur))
                cur = p
                part += 1
            else:
                cur = f"{cur}\n\n{p}" if cur else p
        if cur:
            label = f"{heading} (part {part})" if part > 1 else heading
            chunks.append((label, cur))
    return chunks


def score_section(heading: str, body: str) -> int:
    h_low = (heading or "").lower()
    b_low = (body or "").lower()
    score = 0
    for term, weight in _POSITIVE_MARKERS:
        if term in h_low:
            score += weight * 2
        elif term in b_low:
            score += weight
    for term, weight in _NEGATIVE_MARKERS:
        if term in h_low or term in b_low:
            score += weight
    # Reward dense bulleted/labeled lists (typical of easter egg roundups)
    bullet_lines = sum(
        1 for ln in body.splitlines()
        if ln.lstrip().startswith(("-", "*", "•")) or re.match(r"^\d+\.\s+", ln.lstrip())
    )
    if bullet_lines >= 3:
        score += 8
    return score


def select_best_sections(text: str, max_chars: int = 6500) -> str:
    """Keep the highest-signal sections of an article in original reading order."""
    if not text:
        return ""
    if len(text) <= max_chars:
        return text

    sections = split_markdown_sections(text)
    if not sections:
        return text[:max_chars]

    scored = [
        (idx, score_section(h, b), h, b)
        for idx, (h, b) in enumerate(sections)
    ]
    # Rank by signal density, breaking ties by earlier position
    ranked = sorted(scored, key=lambda x: (-x[1], x[0]))

    chosen_indices: List[int] = []
    used = 0
    for idx, sc, h, b in ranked:
        if sc < -5 and used > 0:
            continue
        chunk_len = len(h) + len(b) + 10
        if used + chunk_len > max_chars:
            if used == 0:
                chosen_indices.append(idx)
                used += chunk_len
            continue
        chosen_indices.append(idx)
        used += chunk_len
        if used >= max_chars * 0.92:
            break

    chosen_indices.sort()
    rendered: List[str] = []
    for idx in chosen_indices:
        h, b = sections[idx]
        rendered.append(f"### {h}\n{b}")
    return "\n\n".join(rendered)[:max_chars]


def format_cast_reference(cast_rows: Sequence[Dict[str, Any]], limit: int = 30) -> str:
    """Group canonical Actor -> Character(s) mappings so the LLM never swaps roles."""
    by_actor: Dict[str, List[str]] = {}
    order: List[str] = []
    for row in cast_rows or []:
        actor = (row.get("name") or "").strip()
        character = (row.get("character") or "").strip()
        if not actor:
            continue
        key = actor.casefold()
        if key not in by_actor:
            if len(order) >= limit:
                continue
            by_actor[key] = []
            order.append(actor)
        if character:
            clean_c = re.sub(r"\s*\(uncredited\)\s*", "", character, flags=re.I).strip()
            if clean_c and clean_c.casefold() not in {c.casefold() for c in by_actor[key]}:
                by_actor[key].append(clean_c)

    lines: List[str] = []
    for actor in order:
        chars = by_actor.get(actor.casefold()) or []
        if chars:
            lines.append(f"- {actor} -> {' / '.join(chars[:3])}")
        else:
            lines.append(f"- {actor}")
    return "\n".join(lines)


def build_context_packet(
    *,
    title: str,
    year: Optional[int] = None,
    release_date: Optional[str] = None,
    overview: str = "",
    aliases: Optional[Sequence[str]] = None,
    director: Optional[str] = None,
    franchise: Optional[str] = None,
    cast_rows: Sequence[Dict[str, Any]] = (),
    tmdb_keywords: Sequence[Dict[str, Any]] = (),
    specialists: Sequence[SpecialistVerdict] = (),
    wiki: Optional[WikiContext] = None,
    articles: Sequence[FetchedArticle] = (),
    max_total_chars: int = 28000,
) -> ContextPacket:
    """Assemble the complete, indexed context packet for structured LLM extraction."""
    packet = ContextPacket(prompt_context="")
    blocks: List[str] = []
    next_id = 1

    # 1. Movie Metadata
    meta_lines = [f"Title: {title}" + (f" ({year})" if year else "")]
    if release_date:
        meta_lines.append(f"Release Date: {release_date}")
    if director:
        meta_lines.append(f"Director: {director}")
    if franchise:
        meta_lines.append(f"Franchise/Collection: {franchise}")
    extra_aliases = [a for a in (aliases or []) if a.casefold() != (title or "").casefold()]
    if extra_aliases:
        meta_lines.append(f"Also Known As: {', '.join(extra_aliases[:5])}")
    synopsis = (overview or "").strip()
    if wiki and wiki.lead and len(wiki.lead) > len(synopsis):
        synopsis = wiki.lead[:800]
    if synopsis:
        meta_lines.append(f"Synopsis: {synopsis[:900]}")
    blocks.append("=== MOVIE METADATA ===\n" + "\n".join(meta_lines))

    # 2. Canonical Cast Reference
    cast_text = format_cast_reference(cast_rows, limit=30)
    if cast_text:
        blocks.append("=== CANONICAL CAST REFERENCE (DO NOT SWAP ROLES) ===\n" + cast_text)

    # 3. Structured Post-Credits Signals
    pc_lines: List[str] = []
    for v in specialists:
        sid = next_id
        next_id += 1
        packet.source_map[sid] = v.url
        summary_bits = [f"has_extra={v.has_any}"]
        if v.has_during_credits is not None:
            summary_bits.append(f"mid_credits={v.has_during_credits}")
        if v.has_after_credits is not None:
            summary_bits.append(f"post_credits={v.has_after_credits}")
        if v.credits_runtime_minutes:
            summary_bits.append(f"credits_minutes={v.credits_runtime_minutes}")
        if v.format_caveat:
            summary_bits.append(f"caveat={v.format_caveat}")
        excerpt = v.raw_excerpt or v.after_desc or v.during_desc or v.spoiler_free_hint or ""
        packet.source_texts[sid] = excerpt
        packet.articles_for_validation.append((v.url, excerpt))
        pc_lines.append(
            f"[S{sid}] {v.source_name.upper()} ({v.url}) — {', '.join(summary_bits)}\n{excerpt[:1200]}"
        )
    kw_names = [
        k.get("name", "")
        for k in (tmdb_keywords or [])
        if k.get("id") in (179430, 179431)
    ]
    if kw_names:
        pc_lines.append(f"TMDB Community Keywords: {', '.join(kw_names)}")
    if pc_lines:
        blocks.append("=== POST-CREDITS SIGNALS ===\n" + "\n\n".join(pc_lines))

    # 4. Ranked Source Excerpts (Web Articles + Wikipedia)
    header_chars = sum(len(b) for b in blocks) + 400
    remaining = max(4000, max_total_chars - header_chars)

    # Build ordered list of text sources: web articles first (post_credits + easter_eggs), then Wikipedia
    source_entries: List[Tuple[str, str, Optional[str], str, int]] = []
    for art in articles[:6]:
        per_budget = 6500 if art.query_kind != "post_credits" else 3500
        source_entries.append((art.url, art.title, art.published_date, art.text, per_budget))
    if wiki:
        wiki_md = wiki.as_article_markdown(max_chars=9000)
        if len(wiki_md) >= 250:
            source_entries.append((wiki.url, f"{wiki.page_title} - Wikipedia", None, wiki_md, 6000))

    excerpt_blocks: List[str] = []
    for url, page_title, pub_date, raw_text, cap in source_entries:
        if remaining < 600:
            break
        budget = min(cap, remaining)
        selected = select_best_sections(raw_text, max_chars=budget)
        if not selected:
            continue
        sid = next_id
        next_id += 1
        packet.source_map[sid] = url
        packet.source_texts[sid] = selected
        # Keep full cleaned text for validation so paraphrased/adjacent facts verify cleanly
        packet.articles_for_validation.append((url, raw_text))
        date_tag = f" ({pub_date})" if pub_date else ""
        title_tag = f" — {page_title}" if page_title else ""
        excerpt_blocks.append(f"[S{sid}] {url}{date_tag}{title_tag}\n{selected}")
        remaining -= len(selected) + 120

    if excerpt_blocks:
        blocks.append("=== SOURCE EXCERPTS ===\n" + "\n\n---\n\n".join(excerpt_blocks))

    packet.prompt_context = "\n\n".join(blocks)
    return packet
