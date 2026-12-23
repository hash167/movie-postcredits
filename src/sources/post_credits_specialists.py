"""Authoritative post-credits specialist connectors & consensus merger.

Supports:
- RunPee (runpee.com) — Day -2 to +1 coverage, credits runtime, spoiler-free notes
- What's After The Credits (aftercredits.com) — multi-decade archive, IMDb ID match
- MediaStinger (mediastinger.com) — stinger taxonomy & community worth-staying score
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import httpx
from bs4 import BeautifulSoup

from src.models import ExtractedPostCredits, PostCreditsScene
from src.sources.net import UA, get_public, slugify


@dataclass
class SpecialistVerdict:
    source_name: str  # "runpee" | "aftercredits" | "mediastinger"
    url: str
    has_any: Optional[bool] = None
    has_during_credits: Optional[bool] = None
    has_after_credits: Optional[bool] = None
    during_desc: Optional[str] = None
    after_desc: Optional[str] = None
    spoiler_free_hint: Optional[str] = None
    worth_staying: Optional[bool] = None
    credits_runtime_minutes: Optional[int] = None
    format_caveat: Optional[str] = None
    raw_excerpt: str = ""


def _clean_text(html: str) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "noscript"]):
        tag.decompose()
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in soup.get_text("\n").splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _year_matches(text: str, expected_year: Optional[int], url: str = "") -> bool:
    """Reject pages clearly about a different-year remake."""
    if not expected_year:
        return True
    # Check URL year first (e.g. /2026/12/dune-part-three-2026/ or -2026-after-the-credits/)
    url_years = [int(y) for y in re.findall(r"\b(19\d\d|20\d\d)\b", url)]
    if url_years and any(abs(y - expected_year) <= 1 for y in url_years):
        return True
    # Look for explicit release date / year near the movie metadata
    head = text[:3000]
    m_rel = re.search(
        r"(?:USA\s+release\s+date|Release\s+Date)\s*:\s*[^\n]{0,40}?\b(19\d\d|20\d\d)\b",
        head,
        re.IGNORECASE,
    )
    if m_rel:
        return abs(int(m_rel.group(1)) - expected_year) <= 1
    m_title_yr = re.search(r"\((19\d\d|20\d\d)\)", head[:600])
    if m_title_yr:
        return abs(int(m_title_yr.group(1)) - expected_year) <= 1
    return True


def parse_runpee_html(
    html: str,
    url: str,
    expected_year: Optional[int] = None,
) -> Optional[SpecialistVerdict]:
    """Parse a RunPee 'is-there-anything-extra-during-the-end-credits-of-...' page."""
    text = _clean_text(html)
    if len(text) < 80 or "Anything Extra" not in text:
        return None
    if not _year_matches(text, expected_year, url):
        return None

    verdict = SpecialistVerdict(source_name="runpee", url=url)

    # Explicit "+Anything Extra? Yes" / "−Anything Extra? No" / "Anything Extra? No"
    m_flag = re.search(
        r"Anything\s+Extra\?\s*(Yes|No)\b",
        text,
        re.IGNORECASE,
    )
    if m_flag:
        verdict.has_any = m_flag.group(1).lower() == "yes"
    elif re.search(r"nothing\s+extra\s+during\s+or\s+after\s+the\s+end\s+credits", text, re.I):
        verdict.has_any = False

    if verdict.has_any is None:
        return None

    # Credits runtime
    m_rt = re.search(
        r"credits\s+run\s+for\s+(?:approximately|about|around)?\s*(\d{1,2})\s+minutes?",
        text,
        re.IGNORECASE,
    )
    if m_rt:
        verdict.credits_runtime_minutes = int(m_rt.group(1))

    # Extract section between "Anything Extra?" and "Timer" / "We have N Peetimes"
    m_block = re.search(
        r"Anything\s+Extra\?(.*?)(?:Timer|We\s+have\s+\d+\s+Peetimes|This\s+is\s+the\s+RunPee\s+app)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    block = (m_block.group(1) if m_block else text[:2500]).strip()
    block_lines = [ln.strip() for ln in block.splitlines() if ln.strip()]

    # Filter out CTA boilerplate inside block
    cleaned_lines = [
        ln for ln in block_lines
        if not any(
            skip in ln.lower()
            for skip in ("get it on", "download on the", "from the runpee app", "click below")
        )
    ]

    # Split spoiler-free vs spoiler block if RunPee spoiler marker is present
    spoiler_idx = next(
        (i for i, ln in enumerate(cleaned_lines) if "spoilers:" in ln.lower() or "click to reveal" in ln.lower()),
        None,
    )
    if spoiler_idx is not None:
        pre = cleaned_lines[:spoiler_idx]
        post = cleaned_lines[spoiler_idx + 1:]
        verdict.spoiler_free_hint = " ".join(pre[:4]).strip()[:400] or None
        spoiler_body = " ".join(post[:6]).strip()
        if spoiler_body:
            if "after the end credits" in block.lower() or "end of the credits" in spoiler_body.lower():
                verdict.has_after_credits = True
                verdict.after_desc = spoiler_body[:600]
            if "during the credits" in block.lower() or "into the credits" in block.lower() or "mid-credit" in block.lower():
                verdict.has_during_credits = True
                if not verdict.after_desc:
                    verdict.during_desc = spoiler_body[:600]
            if not verdict.after_desc and not verdict.during_desc:
                verdict.after_desc = spoiler_body[:600]
    else:
        verdict.spoiler_free_hint = " ".join(cleaned_lines[:4]).strip()[:400] or None

    # Format caveat (e.g. "Varies by theater", "If you see the movie in Infinity Vision", "IMAX")
    if re.search(
        r"varies\s+by\s+theater|only\s+(?:for|in)\s+[A-Z][\w\s]{2,25}screenings?|"
        r"if\s+you\s+see\s+the\s+movie\s+in\s+[A-Z]|for\s+all\s+other\s+film\s+formats",
        block,
        re.I,
    ):
        caveat_lines = [
            ln for ln in cleaned_lines
            if re.search(
                r"varies\s+by\s+theater|format|screenings?|exclusive|if\s+you\s+see\s+the\s+movie\s+in",
                ln,
                re.I,
            )
        ]
        if caveat_lines:
            verdict.format_caveat = " ".join(caveat_lines[:2])[:300]

    if verdict.has_any is False:
        verdict.has_during_credits = False
        verdict.has_after_credits = False
        verdict.worth_staying = False
    elif verdict.has_any is True:
        verdict.worth_staying = True

    verdict.raw_excerpt = "\n".join(cleaned_lines)[:1500]
    return verdict


def parse_aftercredits_html(
    html: str,
    url: str,
    expected_year: Optional[int] = None,
    expected_imdb_id: Optional[str] = None,
) -> Optional[SpecialistVerdict]:
    """Parse an AfterCredits.com movie entry page."""
    if not html:
        return None

    # Check IMDb ID match if present in HTML links
    if expected_imdb_id:
        imdb_links = re.findall(r"imdb\.com/title/(tt\d+)", html, re.IGNORECASE)
        if imdb_links and expected_imdb_id.lower() not in {i.lower() for i in imdb_links}:
            return None

    text = _clean_text(html)
    if "Are There Any Extras During The Credits?" not in text and "Are There Any Extras After The Credits?" not in text:
        return None
    if not _year_matches(text, expected_year, url):
        return None

    verdict = SpecialistVerdict(source_name="aftercredits", url=url)

    m_during = re.search(
        r"Are\s+There\s+Any\s+Extras\s+During\s+The\s+Credits\?\s*(Yes|No)\b",
        text,
        re.IGNORECASE,
    )
    m_after = re.search(
        r"Are\s+There\s+Any\s+Extras\s+After\s+The\s+Credits\?\s*(Yes|No)\b",
        text,
        re.IGNORECASE,
    )
    if m_during:
        verdict.has_during_credits = m_during.group(1).lower() == "yes"
    if m_after:
        verdict.has_after_credits = m_after.group(1).lower() == "yes"

    if verdict.has_during_credits is None and verdict.has_after_credits is None:
        return None

    verdict.has_any = bool(verdict.has_during_credits or verdict.has_after_credits)

    # Extract during-credits description
    if verdict.has_during_credits:
        m_d_desc = re.search(
            r"Click\s+to\s+see\s+what['\u2019]s\s+during\s+the\s+credits\s*(.*?)(?:Are\s+There\s+Any\s+Extras\s+After|Is\s+this\s+stinger|Special\s+thanks|Where\s+to\s+watch)",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if m_d_desc:
            verdict.during_desc = re.sub(r"\s+", " ", m_d_desc.group(1)).strip()[:600] or None

    # Extract after-credits description
    if verdict.has_after_credits:
        m_a_desc = re.search(
            r"Click\s+to\s+see\s+what['\u2019]s\s+after\s+the\s+credits\s*(.*?)(?:Is\s+this\s+stinger|Special\s+thanks|Where\s+to\s+watch|Note:)",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if m_a_desc:
            verdict.after_desc = re.sub(r"\s+", " ", m_a_desc.group(1)).strip()[:600] or None

    # Format caveat / Note / Dedication
    m_note = re.search(r"\bNote:\s*([^\n]{10,300})", text)
    if m_note:
        verdict.format_caveat = m_note.group(1).strip()

    m_ded = re.search(r"\bDedication:\s*([^\n]{10,300})", text)
    if m_ded and not verdict.during_desc:
        verdict.during_desc = m_ded.group(1).strip()

    # Community worth-staying votes: "(+44 rating, 80 votes)" or "(-44 rating, 80 votes)"
    m_worth = re.search(
        r"worth\s+waiting\s+around\s+for\?[^\n]{0,60}\(\s*([+-]?\d+)\s+rating\s*,\s*(\d+)\s+votes?\s*\)",
        text,
        re.IGNORECASE,
    )
    if m_worth:
        score = int(m_worth.group(1))
        votes = int(m_worth.group(2))
        if votes >= 5:
            verdict.worth_staying = score >= 0
    elif verdict.has_any is False:
        verdict.worth_staying = False
    elif verdict.has_any is True:
        verdict.worth_staying = True

    # Build spoiler-free hint
    if verdict.has_during_credits and verdict.has_after_credits:
        verdict.spoiler_free_hint = "Includes both mid-credits and post-credits extras."
    elif verdict.has_during_credits:
        verdict.spoiler_free_hint = "Includes a mid-credits extra during the credits."
    elif verdict.has_after_credits:
        verdict.spoiler_free_hint = "Includes a post-credits scene after the full credits."
    else:
        verdict.spoiler_free_hint = "No extra scenes during or after the credits."

    # Compact raw excerpt for LLM context
    m_section = re.search(
        r"(Are\s+There\s+Any\s+Extras\s+During.*?)(?:Where\s+to\s+watch|TAGS\b|We\s+were\s+unable\s+to\s+load)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    verdict.raw_excerpt = (m_section.group(1) if m_section else text[:1500]).strip()[:1500]
    return verdict


def parse_mediastinger_html(
    html: str,
    url: str,
    expected_year: Optional[int] = None,
) -> Optional[SpecialistVerdict]:
    """Parse a MediaStinger.com movie after-the-credits page."""
    text = _clean_text(html)
    if len(text) < 200:
        return None
    if not _year_matches(text, expected_year, url):
        return None

    verdict = SpecialistVerdict(source_name="mediastinger", url=url)
    low = text[:3500].lower()

    if "currently no after credits info" in low:
        return None
    if "no extras during or after the credits" in low or "no extra scenes during or after" in low:
        verdict.has_any = False
        verdict.has_during_credits = False
        verdict.has_after_credits = False
        verdict.worth_staying = False
        verdict.spoiler_free_hint = "No extras during or after the credits."
    elif "extra scenes during and after" in low or "during and after the credits" in low:
        verdict.has_any = True
        verdict.has_during_credits = True
        verdict.has_after_credits = True
        verdict.worth_staying = True
        verdict.spoiler_free_hint = "Extra scenes during and after the credits."
    elif "extra scene during the credits" in low or "extra images during" in low or "extra animations during" in low:
        verdict.has_any = True
        verdict.has_during_credits = True
        verdict.has_after_credits = False
        verdict.worth_staying = True
        verdict.spoiler_free_hint = "Extra content during the credits."
    elif (
        "extra scene after the credits" in low
        or "extra audio after the credits" in low
        or "extra tribute after the credits" in low
    ):
        verdict.has_any = True
        verdict.has_during_credits = False
        verdict.has_after_credits = True
        verdict.worth_staying = True
        verdict.spoiler_free_hint = "Extra content after the credits."
    else:
        return None

    verdict.raw_excerpt = text[:1500]
    return verdict


_SPECIALIST_DOMAINS: Tuple[Tuple[str, str], ...] = (
    ("runpee.com", "runpee"),
    ("aftercredits.com", "aftercredits"),
    ("mediastinger.com", "mediastinger"),
)


def specialist_source_for_url(url: str) -> Optional[str]:
    """Return specialist source name only when the URL hostname matches the domain."""
    from urllib.parse import urlparse

    host = (urlparse(url or "").hostname or "").lower().rstrip(".")
    if not host:
        return None
    for domain, source_name in _SPECIALIST_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return source_name
    return None


def parse_specialist_url(
    url: str,
    html: str,
    expected_year: Optional[int] = None,
    expected_imdb_id: Optional[str] = None,
) -> Optional[SpecialistVerdict]:
    """Dispatch HTML to the matching specialist parser based on parsed hostname."""
    source = specialist_source_for_url(url)
    if source == "runpee":
        return parse_runpee_html(html, url, expected_year=expected_year)
    if source == "aftercredits":
        return parse_aftercredits_html(
            html, url, expected_year=expected_year, expected_imdb_id=expected_imdb_id
        )
    if source == "mediastinger":
        return parse_mediastinger_html(html, url, expected_year=expected_year)
    return None


class PostCreditsSpecialists:
    """Fetch deterministic post-credits verdicts from RunPee, AfterCredits, and MediaStinger."""

    def __init__(self, timeout: float = 10.0):
        self.timeout = timeout
        self.headers = {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        }

    def _candidate_urls(
        self,
        title: str,
        year: Optional[int] = None,
        release_date: Optional[str] = None,
        aliases: Optional[Sequence[str]] = None,
    ) -> List[Tuple[str, str]]:
        """Generate predictable specialist URLs for any movie title + year."""
        slugs: List[str] = []
        for candidate in [title, *(aliases or [])]:
            s = slugify(candidate)
            if s and s not in slugs:
                slugs.append(s)
            # Also try without leading "the-"
            if s.startswith("the-") and s[4:] not in slugs:
                slugs.append(s[4:])
        slugs = slugs[:2]

        urls: List[Tuple[str, str]] = []
        for s in slugs:
            urls.append(("runpee", f"https://runpee.com/is-there-anything-extra-during-the-end-credits-of-{s}/"))
            if year:
                urls.append(("mediastinger", f"https://mediastinger.com/{s}-{year}-after-the-credits/"))
            # AfterCredits uses /YYYY/MM/slug-YYYY/ when release month is known
            if release_date and len(release_date) >= 7 and year:
                ym_y, ym_m = release_date[:4], release_date[5:7]
                if ym_y.isdigit() and ym_m.isdigit():
                    urls.append(("aftercredits", f"https://aftercredits.com/{ym_y}/{ym_m}/{s}-{year}/"))
        return urls

    async def _fetch_one(
        self,
        client: httpx.AsyncClient,
        source_name: str,
        url: str,
        year: Optional[int],
        imdb_id: Optional[str],
    ) -> Optional[SpecialistVerdict]:
        try:
            r = await get_public(client, url, headers=self.headers)
            if r is None or r.status_code != 200:
                return None
            if "text/html" not in (r.headers.get("content-type") or "").lower():
                return None
            return parse_specialist_url(
                str(r.url),
                r.text,
                expected_year=year,
                expected_imdb_id=imdb_id,
            )
        except Exception:
            return None

    async def fetch_verdicts(
        self,
        title: str,
        year: Optional[int] = None,
        release_date: Optional[str] = None,
        imdb_id: Optional[str] = None,
        aliases: Optional[Sequence[str]] = None,
        extra_urls: Optional[Sequence[str]] = None,
    ) -> List[SpecialistVerdict]:
        """Query predictable specialist URLs + any search-discovered specialist URLs in parallel."""
        candidates = self._candidate_urls(title, year, release_date, aliases)
        seen_urls = {u for _, u in candidates}
        for u in extra_urls or []:
            if not u or u in seen_urls:
                continue
            src = specialist_source_for_url(u)
            if src:
                candidates.append((src, u))
                seen_urls.add(u)

        if not candidates:
            return []

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
            tasks = [
                self._fetch_one(client, src, u, year, imdb_id)
                for src, u in candidates
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)

        # Keep at most one verdict per source_name
        by_source: Dict[str, SpecialistVerdict] = {}
        for res in results:
            if isinstance(res, SpecialistVerdict) and res.source_name not in by_source:
                by_source[res.source_name] = res
        return list(by_source.values())


def merge_post_credits(
    verdicts: Sequence[SpecialistVerdict],
    tmdb_credits: Optional[PostCreditsScene] = None,
    llm_credits: Optional[ExtractedPostCredits] = None,
    source_id_to_url: Optional[Dict[int, str]] = None,
) -> PostCreditsScene:
    """Deterministically merge specialist verdicts, TMDB keywords, and LLM extraction."""
    yes_votes = 0
    no_votes = 0
    has_mid = False
    has_post = False
    mid_desc: Optional[str] = None
    post_desc: Optional[str] = None
    hint: Optional[str] = None
    worth_staying: Optional[bool] = None
    credits_runtime: Optional[int] = None
    format_caveat: Optional[str] = None
    sources: List[str] = []

    # 1. Authoritative specialist votes (weight 2 each)
    for v in verdicts:
        if v is None:
            continue
        sources.append(v.url)
        if v.has_any is True:
            yes_votes += 2
        elif v.has_any is False:
            no_votes += 2
        if v.has_during_credits:
            has_mid = True
        if v.has_after_credits:
            has_post = True
        if v.during_desc and not mid_desc:
            mid_desc = v.during_desc
        if v.after_desc and not post_desc:
            post_desc = v.after_desc
        if v.spoiler_free_hint and not hint:
            hint = v.spoiler_free_hint
        if v.credits_runtime_minutes and credits_runtime is None:
            credits_runtime = v.credits_runtime_minutes
        if v.format_caveat and not format_caveat:
            format_caveat = v.format_caveat
        if v.worth_staying is not None and worth_staying is None:
            worth_staying = v.worth_staying

    # 2. TMDB keywords (positive-only signal — absence of TMDB tag does NOT mean no scene!)
    if tmdb_credits and tmdb_credits.has_scene:
        yes_votes += 1
        sources.append("tmdb:keywords")
        joined = " ".join(tmdb_credits.descriptions or []).lower()
        if "duringcreditsstinger" in joined:
            has_mid = True
        if "aftercreditsstinger" in joined:
            has_post = True

    # 3. LLM extraction grounded in articles
    if llm_credits:
        if llm_credits.status == "confirmed_yes" or llm_credits.has_mid_credits or llm_credits.has_post_credits:
            yes_votes += 2 if llm_credits.confidence == "high" else 1
            if llm_credits.has_mid_credits:
                has_mid = True
            if llm_credits.has_post_credits:
                has_post = True
        elif llm_credits.status == "confirmed_no":
            no_votes += 2 if llm_credits.confidence == "high" else 1

        # Prefer cleaner LLM-synthesized descriptions/hints when available
        if llm_credits.mid_credits_summary:
            mid_desc = llm_credits.mid_credits_summary.strip()
        if llm_credits.post_credits_summary:
            post_desc = llm_credits.post_credits_summary.strip()
        if llm_credits.spoiler_free_hint:
            hint = llm_credits.spoiler_free_hint.strip()
        if llm_credits.credits_runtime_minutes and credits_runtime is None:
            credits_runtime = llm_credits.credits_runtime_minutes
        if llm_credits.format_caveat and not format_caveat:
            format_caveat = llm_credits.format_caveat.strip()
        if llm_credits.worth_staying is not None and worth_staying is None:
            worth_staying = llm_credits.worth_staying
        if source_id_to_url:
            for sid in llm_credits.source_ids or []:
                u = source_id_to_url.get(sid)
                if u and u not in sources:
                    sources.append(u)

    # 4. Resolve consensus status & confidence
    if yes_votes > 0 and yes_votes >= no_votes:
        status = "confirmed_yes"
        has_scene = True
        confidence = "high" if (yes_votes >= 3 and no_votes == 0) else "medium"
    elif no_votes > 0 and yes_votes == 0:
        status = "confirmed_no"
        has_scene = False
        confidence = "high" if no_votes >= 3 else "medium"
        mid_desc = None
        post_desc = None
        worth_staying = False
    else:
        status = "unknown"
        has_scene = False
        confidence = "low"

    # Compute scene_count accurately
    if not has_scene:
        scene_count = 0
    else:
        llm_count = (llm_credits.scene_count if llm_credits else 0) or 0
        min_count = max(1, int(has_mid) + int(has_post))
        scene_count = max(min_count, llm_count)
        if worth_staying is None:
            worth_staying = True

    # Construct clean default hint if still missing
    if not hint:
        if status == "confirmed_yes":
            if has_mid and has_post:
                hint = "Includes both mid-credits and post-credits scenes."
            elif has_mid:
                hint = "Includes a mid-credits scene."
            else:
                hint = "Includes a post-credits scene."
        elif status == "confirmed_no":
            hint = "Confirmed: no extra scenes during or after the credits."
            if credits_runtime:
                hint += f" Credits run ~{credits_runtime} min."

    descriptions: List[str] = []
    if mid_desc:
        descriptions.append(mid_desc)
    if post_desc:
        descriptions.append(post_desc)

    return PostCreditsScene(
        has_scene=has_scene,
        scene_count=scene_count,
        descriptions=descriptions,
        worth_staying=worth_staying,
        spoiler_free_hint=hint,
        status=status,
        mid_credits=mid_desc,
        post_credits=post_desc,
        credits_runtime_minutes=credits_runtime,
        format_caveat=format_caveat,
        confidence=confidence,
        sources=list(dict.fromkeys(sources)),
    )
