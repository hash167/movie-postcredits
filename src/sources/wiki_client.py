"""Free, zero-key Wikidata + Wikipedia MediaWiki API client.

Provides deterministic film resolution (via TMDB wikidata_id or year-qualified
search), full plot summary, complete cast including uncredited/surprise cameos,
aliases, and production/costume/music trivia sections for any movie.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx

from src.sources.net import WIKI_UA

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"

# Sections worth feeding to the extractor (beyond Plot and Cast)
_HIGH_SIGNAL_SECTION_KEYWORDS = (
    "production",
    "costume",
    "design",
    "filming",
    "music",
    "score",
    "soundtrack",
    "writing",
    "casting",
    "theme",
    "post-production",
    "post-credits",
    "mid-credits",
    "easter egg",
    "trivia",
    "visual effects",
    "release",
    "sequel",
    "homage",
    "allusion",
)

_SKIP_SECTION_TITLES = {
    "references",
    "external links",
    "see also",
    "further reading",
    "notes",
    "accolades",
    "box office",
    "home media",
    "marketing",
}

_CAST_LINE_RE = re.compile(
    r"^(?P<actor>[A-Z][A-Za-z\u00C0-\u024F'.\-]+(?:\s+[A-Z][A-Za-z\u00C0-\u024F'.\-]+){0,4})"
    r"\s+as\s+"
    r"(?P<char>[^:;\.\n(]{2,80})"
)


@dataclass
class WikiContext:
    page_title: str
    url: str
    aliases: List[str] = field(default_factory=list)
    lead: str = ""
    plot: str = ""
    cast_rows: List[Dict[str, str]] = field(default_factory=list)
    sections: List[Tuple[str, str]] = field(default_factory=list)

    def as_article_markdown(self, max_chars: int = 12000) -> str:
        """Render the highest-signal Wikipedia sections as compact Markdown."""
        parts: List[str] = []
        if self.lead:
            parts.append(f"## Overview\n{self.lead[:1500]}")
        if self.plot:
            parts.append(f"## Plot\n{self.plot[:3500]}")
        for heading, body in self.sections:
            if not body.strip():
                continue
            parts.append(f"## {heading}\n{body[:2500]}")
        joined = "\n\n".join(parts)
        return joined[:max_chars]


def parse_wikipedia_extract(extract_text: str) -> Tuple[str, Dict[str, str]]:
    """Split MediaWiki plain-text extract into (lead, {section_title: text})."""
    if not extract_text:
        return "", {}
    lines = extract_text.splitlines()
    lead_lines: List[str] = []
    sections: Dict[str, List[str]] = {}
    current_heading: Optional[str] = None
    heading_re = re.compile(r"^={2,4}\s*(.+?)\s*={2,4}$")

    for line in lines:
        m = heading_re.match(line.strip())
        if m:
            current_heading = m.group(1).strip()
            sections.setdefault(current_heading, [])
        elif current_heading is None:
            lead_lines.append(line)
        else:
            sections[current_heading].append(line)

    lead = "\n".join(lead_lines).strip()
    cleaned = {k: "\n".join(v).strip() for k, v in sections.items() if "\n".join(v).strip()}
    return lead, cleaned


def parse_cast_from_wiki_section(cast_text: str) -> List[Dict[str, str]]:
    """Extract Actor -> Character pairs from a Wikipedia Cast section.

    Catches uncredited/surprise cameos and dual-role notes that TMDB may miss.
    """
    rows: List[Dict[str, str]] = []
    seen = set()
    if not cast_text:
        return rows

    for raw_line in cast_text.splitlines():
        line = raw_line.strip(" \t*-•")
        if not line or len(line) < 6:
            continue
        m = _CAST_LINE_RE.match(line)
        if m:
            actor = m.group("actor").strip()
            char = re.sub(r"\s+", " ", m.group("char")).strip(" ,:-")
            # Split dual/slash roles like "Victor von Doom / Doctor Doom" cleanly
            if actor and char and len(actor.split()) >= 2:
                key = (actor.casefold(), char.casefold())
                if key not in seen:
                    seen.add(key)
                    rows.append({"name": actor, "character": char})
        # Also detect inline "also portrays / also appears as" dual-role mentions
        dual = re.search(
            r"\b(?P<surname>[A-Z][a-z]+)\s+also\s+(?:portrays|plays|appears as)\s+(?:a\s+variant\s+of\s+)?(?P<char>[A-Z][A-Za-z0-9'.\-]+(?:\s+[A-Z][A-Za-z0-9'.\-]+){0,3})",
            line,
        )
        if dual and rows:
            surname = dual.group("surname").casefold()
            extra_char = dual.group("char").strip(" ,.:;")
            parent = next(
                (r["name"] for r in reversed(rows) if surname in r["name"].casefold()),
                None,
            )
            if parent and extra_char:
                key = (parent.casefold(), extra_char.casefold())
                if key not in seen:
                    seen.add(key)
                    rows.append({"name": parent, "character": extra_char})
    return rows


class WikipediaClient:
    """Async Wikidata + English Wikipedia MediaWiki API client."""

    def __init__(self, timeout: float = 12.0):
        self.timeout = timeout
        self.headers = {"User-Agent": WIKI_UA, "Accept": "application/json"}

    async def resolve_from_wikidata(
        self, client: httpx.AsyncClient, wikidata_id: str
    ) -> Tuple[Optional[str], List[str]]:
        """Return (enwiki_title, english_aliases) for a Wikidata Q-ID."""
        qid = (wikidata_id or "").strip().upper()
        if not re.match(r"^Q\d+$", qid):
            return None, []
        params = {
            "action": "wbgetentities",
            "ids": qid,
            "props": "sitelinks|aliases|labels",
            "sitefilter": "enwiki",
            "languages": "en",
            "format": "json",
        }
        r = await client.get(WIKIDATA_API, params=params)
        if r.status_code != 200:
            return None, []
        entity = ((r.json() or {}).get("entities") or {}).get(qid) or {}
        enwiki = ((entity.get("sitelinks") or {}).get("enwiki") or {}).get("title")
        aliases: List[str] = []
        for row in (entity.get("aliases") or {}).get("en") or []:
            val = (row.get("value") or "").strip()
            if val:
                aliases.append(val)
        label = ((entity.get("labels") or {}).get("en") or {}).get("value")
        if label:
            aliases.insert(0, label.strip())
        return enwiki, aliases

    async def search_wikipedia_film(
        self, client: httpx.AsyncClient, title: str, year: Optional[int] = None
    ) -> Optional[str]:
        """Fallback film page resolution via Wikipedia search API with year check."""
        q = f"{title} {year} film" if year else f"{title} film"
        params = {
            "action": "query",
            "list": "search",
            "srsearch": q,
            "srlimit": 5,
            "format": "json",
        }
        r = await client.get(WIKIPEDIA_API, params=params)
        if r.status_code != 200:
            return None
        hits = ((r.json() or {}).get("query") or {}).get("search") or []
        title_cf = (title or "").casefold().strip()
        year_str = str(year) if year else ""
        for hit in hits:
            page_title = (hit.get("title") or "").strip()
            snippet = (hit.get("snippet") or "").lower()
            pt_cf = page_title.casefold()
            if not page_title or "soundtrack" in pt_cf or "marketing of" in pt_cf or "production of" in pt_cf:
                continue
            # Prefer exact title or "(YYYY film)" / "(film)" matches
            title_ok = title_cf in pt_cf or pt_cf.startswith(title_cf.split(":")[0])
            film_ok = "film" in pt_cf or "film" in snippet
            year_ok = (not year_str) or (year_str in pt_cf) or (year_str in snippet)
            if title_ok and film_ok and year_ok:
                return page_title
        return None

    async def fetch_movie_context(
        self,
        title: str,
        year: Optional[int] = None,
        wikidata_id: Optional[str] = None,
    ) -> Optional[WikiContext]:
        """Fetch structured plot, cast, aliases, and production/trivia sections from Wikipedia."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout, headers=self.headers) as client:
                page_title: Optional[str] = None
                aliases: List[str] = []
                if wikidata_id:
                    page_title, aliases = await self.resolve_from_wikidata(client, wikidata_id)
                if not page_title:
                    page_title = await self.search_wikipedia_film(client, title, year)
                if not page_title:
                    return None

                params = {
                    "action": "query",
                    "titles": page_title,
                    "prop": "extracts",
                    "explaintext": 1,
                    "exsectionformat": "wiki",
                    "redirects": 1,
                    "format": "json",
                }
                r = await client.get(WIKIPEDIA_API, params=params)
                if r.status_code != 200:
                    return None
                pages = ((r.json() or {}).get("query") or {}).get("pages") or {}
                page = next(iter(pages.values()), None)
                if not page or page.get("missing") is not None:
                    return None

                canonical_title = (page.get("title") or page_title).strip()
                extract = page.get("extract") or ""
                if len(extract) < 200:
                    return None

                # Remake safety check: if year was specified, verify the lead mentions year (or +/-1)
                lead, sections_map = parse_wikipedia_extract(extract)
                if year:
                    lead_years = {int(y) for y in re.findall(r"\b(19\d\d|20\d\d)\b", lead[:1000])}
                    if lead_years and not any(abs(y - year) <= 1 for y in lead_years):
                        return None

                plot = ""
                cast_rows: List[Dict[str, str]] = []
                kept_sections: List[Tuple[str, str]] = []

                for sec_title, sec_body in sections_map.items():
                    low = sec_title.casefold().strip()
                    if low in _SKIP_SECTION_TITLES:
                        continue
                    if low == "plot" or low == "synopsis":
                        plot = sec_body
                    elif low == "cast" or low == "voice cast":
                        cast_rows.extend(parse_cast_from_wiki_section(sec_body))
                    elif any(k in low for k in _HIGH_SIGNAL_SECTION_KEYWORDS):
                        kept_sections.append((sec_title, sec_body))

                url = f"https://en.wikipedia.org/wiki/{quote(canonical_title.replace(' ', '_'))}"
                return WikiContext(
                    page_title=canonical_title,
                    url=url,
                    aliases=aliases,
                    lead=lead,
                    plot=plot,
                    cast_rows=cast_rows,
                    sections=kept_sections,
                )
        except Exception as e:
            print(f"  ⚠️  Wikipedia lookup failed ({title}): {e}", flush=True)
            return None
