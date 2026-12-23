"""Pluggable web search client ($0 self-hosted SearXNG + API & HTML fallbacks).

Features:
- Separate query budgets for post-credits and easter eggs (no query starvation).
- Adaptive fallback query for standalone/prestige/indie/international films.
- Anti-spam, piracy PDF, and pre-release trailer-breakdown filtering.
- Domain quality ranking across authoritative film & entertainment sites.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from src.sources.net import UA, is_public_http_url

SKIP_HOSTS = {
    "duckduckgo.com",
    "html.duckduckgo.com",
    "lite.duckduckgo.com",
    "youtube.com",
    "youtu.be",
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "tiktok.com",
    "imdb.com",
    "reddit.com",
    "old.reddit.com",
    "brave.com",
    "search.brave.com",
    "cdn.search.brave.com",
    "bing.com",
    "microsoft.com",
    "amazon.com",
    "google.com",
    "googleusercontent.com",
    "pinterest.com",
    "threads.net",
    "apps.apple.com",
    "play.google.com",
}

# High-signal entertainment, film analysis, wiki, and specialist domains.
PRIORITY_DOMAINS: Dict[str, int] = {
    "runpee.com": 30,
    "aftercredits.com": 30,
    "mediastinger.com": 28,
    "gamesradar.com": 24,
    "slashfilm.com": 22,
    "ign.com": 22,
    "screenrant.com": 20,
    "collider.com": 20,
    "denofgeek.com": 20,
    "comicbook.com": 18,
    "cbr.com": 18,
    "nerdist.com": 18,
    "tvtropes.org": 18,
    "variety.com": 17,
    "hollywoodreporter.com": 17,
    "ew.com": 17,
    "polygon.com": 16,
    "vulture.com": 16,
    "indiewire.com": 16,
    "empireonline.com": 16,
    "avclub.com": 15,
    "looper.com": 15,
    "mashable.com": 14,
    "cineworld.co.uk": 14,
    "winteriscoming.net": 14,
    "thewrap.com": 14,
    "deadline.com": 13,
    "time.com": 13,
    "esquire.com": 13,
    "vanityfair.com": 13,
    "fandom.com": 12,
    "wikipedia.org": 12,
}

_SPAM_OR_TRAILER_URL_RE = re.compile(
    r"(?:\.pdf(?:\?|$)|full[-_]?movie|4khd|ibomma|mp4moviez|filmy4wap|watch[-_]?online[-_]?free|"
    r"trailer[-_]?breakdown|[-_/]trailer[-_/]|teaser[-_]?trailer|trailer[-_]?easter[-_]?eggs|"
    r"release[-_]?date[-_]?cast[-_]?trailer)",
    re.IGNORECASE,
)

_TRAILER_TITLE_RE = re.compile(
    r"\b(?:trailer\s+breakdown|teaser\s+trailer|official\s+trailer|full\s*movie\s+online|download.*4k)\b",
    re.IGNORECASE,
)


@dataclass
class SearchHit:
    url: str
    title: str = ""
    snippet: str = ""
    published_date: Optional[str] = None
    query_kind: str = "easter_eggs"  # post_credits | easter_eggs | fallback
    score: int = 0


def ddg_unwrap(href: str) -> str:
    """Unwrap DDG /l/?uddg= redirects, including relative /l/? paths."""
    if not href:
        return ""
    href = href.replace("&amp;", "&").strip()
    if href.startswith("//"):
        href = "https:" + href
    elif href.startswith("/l/"):
        href = "https://duckduckgo.com" + href
    parsed = urlparse(href)
    host = (parsed.netloc or "").lower()
    if "duckduckgo.com" in host and parsed.path.startswith("/l/"):
        qs = parse_qs(parsed.query)
        if qs.get("uddg"):
            return unquote(qs["uddg"][0])
    if parsed.path.startswith("/l/") and "uddg=" in (parsed.query or href):
        qs = parse_qs(parsed.query or href.split("?", 1)[-1])
        if qs.get("uddg"):
            return unquote(qs["uddg"][0])
    return href


def brave_unwrap(href: str) -> str:
    if not href:
        return ""
    href = href.replace("&amp;", "&").strip()
    parsed = urlparse(href)
    qs = parse_qs(parsed.query)
    if qs.get("click_url"):
        return unquote(qs["click_url"][0])
    if href.startswith("/a/redirect") and "click_url=" in href:
        qs = parse_qs(href.split("?", 1)[-1])
        if qs.get("click_url"):
            return unquote(qs["click_url"][0])
    return href


def _host_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def usable_url(href: str, *, allow_spam_check: bool = True) -> str:
    url = brave_unwrap(ddg_unwrap(href))
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    if not is_public_http_url(url):
        return ""
    host = _host_of(url)
    if not host or host in SKIP_HOSTS:
        return ""
    if any(host == s or host.endswith("." + s) for s in SKIP_HOSTS):
        return ""
    if allow_spam_check and _SPAM_OR_TRAILER_URL_RE.search(url):
        return ""
    return url


async def async_usable_url(href: str, *, allow_spam_check: bool = True) -> str:
    """Non-blocking variant of usable_url for async search providers."""
    return await asyncio.to_thread(usable_url, href, allow_spam_check=allow_spam_check)


def domain_priority(url: str) -> int:
    host = _host_of(url)
    if host in PRIORITY_DOMAINS:
        return PRIORITY_DOMAINS[host]
    for dom, pts in PRIORITY_DOMAINS.items():
        if host.endswith("." + dom):
            return pts
    return 0


def _score_hit(hit: SearchHit) -> int:
    score = domain_priority(hit.url)
    blob = f"{hit.url} {hit.title} {hit.snippet}".lower()
    if _TRAILER_TITLE_RE.search(blob):
        return -100
    if hit.query_kind == "post_credits":
        if any(k in blob for k in ("post-credit", "post credit", "mid-credit", "after credits", "stinger", "anything extra")):
            score += 12
    else:
        if any(k in blob for k in ("easter egg", "hidden detail", "cameo", "reference", "callback", "homage", "missed")):
            score += 12
        if "ending explained" in blob or "book differences" in blob:
            score += 6
    if any(k in blob for k in ("how to watch", "streaming release", "ticket", "showtimes", "full movie free")):
        score -= 15
    return score


def _ddg_hrefs(html: str) -> List[str]:
    hrefs = re.findall(r'class="result__a"[^>]*href="([^"]*)"', html)
    if not hrefs:
        hrefs = re.findall(r'href="([^"]*)"[^>]*class="result__a"', html)
    if not any(hrefs):
        hrefs = re.findall(r'href="(/l/\?[^"]+|https?://[^"]+)"', html)
    return [h for h in hrefs if h]


def _brave_hrefs(html: str) -> List[str]:
    hrefs = re.findall(
        r'class="result-wrapper[^"]*"[\s\S]{0,1500}?href="([^"]+)"',
        html,
    )
    if not hrefs:
        hrefs = re.findall(r'href="(https?://[^"]+)"', html)
    hrefs += re.findall(r'href="(/a/redirect\?[^"]+)"', html)
    return [h for h in hrefs if h]


class SearchClient:
    """Multi-provider search client favoring $0 self-hosted SearXNG."""

    def __init__(self):
        self.searxng_url = os.getenv("SEARXNG_URL", "").strip().rstrip("/")
        self.search_provider = (os.getenv("SEARCH_PROVIDER", "auto") or "auto").strip().lower()
        self.serper_api_key = os.getenv("SERPER_API_KEY", "").strip()
        self.brave_api_key = os.getenv("BRAVE_API_KEY", "").strip()
        self.last_provider_used = "none"

    def _provider_chain(self) -> List[str]:
        if self.search_provider != "auto":
            return [self.search_provider, "html"] if self.search_provider != "html" else ["html"]
        chain: List[str] = []
        if self.searxng_url:
            chain.append("searxng")
        if self.serper_api_key:
            chain.append("serper")
        if self.brave_api_key:
            chain.append("brave")
        chain.append("html")
        return chain

    async def _query_searxng(
        self, client: httpx.AsyncClient, query: str, kind: str
    ) -> List[SearchHit]:
        if not self.searxng_url:
            return []
        params = {
            "q": query,
            "format": "json",
            "language": "en-US",
            "safesearch": 0,
            "categories": "general",
        }
        r = await client.get(f"{self.searxng_url}/search", params=params)
        r.raise_for_status()
        data = r.json() or {}
        hits: List[SearchHit] = []
        for item in (data.get("results") or [])[:15]:
            raw_url = (item.get("url") or "").strip()
            clean = await async_usable_url(raw_url)
            if not clean:
                continue
            pub = item.get("publishedDate") or item.get("pubdate") or None
            if isinstance(pub, str):
                pub = pub.strip()[:10] or None
            hit = SearchHit(
                url=clean,
                title=(item.get("title") or "").strip(),
                snippet=(item.get("content") or "").strip(),
                published_date=pub,
                query_kind=kind,
            )
            hit.score = _score_hit(hit)
            if hit.score >= -20:
                hits.append(hit)
        return hits

    async def _query_serper(
        self, client: httpx.AsyncClient, query: str, kind: str
    ) -> List[SearchHit]:
        if not self.serper_api_key:
            return []
        r = await client.post(
            "https://google.serper.dev/search",
            headers={"X-API-KEY": self.serper_api_key, "Content-Type": "application/json"},
            json={"q": query, "num": 10},
        )
        r.raise_for_status()
        data = r.json() or {}
        hits: List[SearchHit] = []
        for item in (data.get("organic") or [])[:12]:
            clean = await async_usable_url(item.get("link") or "")
            if not clean:
                continue
            hit = SearchHit(
                url=clean,
                title=(item.get("title") or "").strip(),
                snippet=(item.get("snippet") or "").strip(),
                published_date=(item.get("date") or "").strip() or None,
                query_kind=kind,
            )
            hit.score = _score_hit(hit)
            if hit.score >= -20:
                hits.append(hit)
        return hits

    async def _query_brave_api(
        self, client: httpx.AsyncClient, query: str, kind: str
    ) -> List[SearchHit]:
        if not self.brave_api_key:
            return []
        r = await client.get(
            "https://api.search.brave.com/res/v1/web/search",
            headers={
                "Accept": "application/json",
                "X-Subscription-Token": self.brave_api_key,
            },
            params={"q": query, "count": 10},
        )
        r.raise_for_status()
        data = r.json() or {}
        results = ((data.get("web") or {}).get("results")) or []
        hits: List[SearchHit] = []
        for item in results[:12]:
            clean = await async_usable_url(item.get("url") or "")
            if not clean:
                continue
            hit = SearchHit(
                url=clean,
                title=(item.get("title") or "").strip(),
                snippet=(item.get("description") or "").strip(),
                published_date=(item.get("page_age") or "").strip()[:10] or None,
                query_kind=kind,
            )
            hit.score = _score_hit(hit)
            if hit.score >= -20:
                hits.append(hit)
        return hits

    async def _query_html_fallback(
        self, client: httpx.AsyncClient, query: str, kind: str
    ) -> List[SearchHit]:
        headers = {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        }
        hits: List[SearchHit] = []
        seen = set()
        ddg_ok = False
        try:
            r = await client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": query},
                headers=headers,
            )
            print(
                f"  DDG status={r.status_code} html_len={len(r.text)} q={query!r}",
                flush=True,
            )
            if r.status_code == 200 and "anomaly-modal" not in r.text:
                for href in _ddg_hrefs(r.text):
                    clean = await async_usable_url(href)
                    if clean and clean not in seen:
                        seen.add(clean)
                        h = SearchHit(url=clean, query_kind=kind)
                        h.score = _score_hit(h)
                        if h.score >= -20:
                            hits.append(h)
                ddg_ok = len(hits) > 0
            else:
                print("  DDG blocked or challenge; will try Brave HTML", flush=True)
        except Exception as e:
            print(f"  ⚠️  DDG search failed ({query}): {e}", flush=True)

        if not ddg_ok:
            try:
                br = await client.get(
                    "https://search.brave.com/search",
                    params={"q": query},
                    headers=headers,
                )
                print(
                    f"  Brave status={br.status_code} html_len={len(br.text)} q={query!r}",
                    flush=True,
                )
                if br.status_code == 200:
                    for href in _brave_hrefs(br.text):
                        clean = await async_usable_url(href)
                        if clean and clean not in seen:
                            seen.add(clean)
                            h = SearchHit(url=clean, query_kind=kind)
                            h.score = _score_hit(h)
                            if h.score >= -20:
                                hits.append(h)
            except Exception as e:
                print(f"  ⚠️  Brave search failed ({query}): {e}", flush=True)
        return hits

    async def _run_query(
        self, client: httpx.AsyncClient, query: str, kind: str
    ) -> List[SearchHit]:
        for provider in self._provider_chain():
            try:
                if provider == "searxng":
                    res = await self._query_searxng(client, query, kind)
                elif provider == "serper":
                    res = await self._query_serper(client, query, kind)
                elif provider == "brave":
                    res = await self._query_brave_api(client, query, kind)
                else:
                    res = await self._query_html_fallback(client, query, kind)
                if res:
                    self.last_provider_used = provider
                    return res
            except Exception as e:
                print(f"  ⚠️  search provider {provider} failed ({query}): {e}", flush=True)
                continue
        return []

    def build_queries(
        self,
        title: str,
        year: Optional[int],
        *,
        original_title: Optional[str] = None,
        fallback_only: bool = False,
    ) -> List[Tuple[str, str]]:
        """Build anti-trailer, year-disambiguated search queries for any movie."""
        quoted = f'"{title}"' if " " in (title or "") else (title or "")
        year_part = f" {year}" if year else ""
        if fallback_only:
            queries = [
                (
                    "fallback",
                    f'{quoted}{year_part} ("hidden details" OR "callbacks" OR "homage" OR "ending explained" OR "trivia") -trailer -fullmovie',
                )
            ]
            if original_title and original_title.casefold() != (title or "").casefold():
                oq = f'"{original_title}"' if " " in original_title else original_title
                queries.append(
                    ("fallback", f'{oq}{year_part} ("easter eggs" OR "post-credits" OR "trivia") -trailer')
                )
            return queries

        return [
            (
                "post_credits",
                f'{quoted}{year_part} ("post-credits" OR "mid-credits" OR "after credits") scene -trailer -fullmovie',
            ),
            (
                "easter_eggs",
                f'{quoted}{year_part} ("easter eggs" OR "hidden details" OR "references" OR "cameos") -trailer -rumor -fullmovie',
            ),
        ]

    async def search_movie_articles(
        self,
        title: str,
        year: Optional[int] = None,
        *,
        original_title: Optional[str] = None,
        max_post_credits: int = 4,
        max_easter_eggs: int = 7,
    ) -> List[SearchHit]:
        """Run separate post-credits and easter-egg searches and return ranked, deduplicated hits."""
        queries = self.build_queries(title, year, original_title=original_title)
        pc_hits: List[SearchHit] = []
        egg_hits: List[SearchHit] = []

        async with httpx.AsyncClient(timeout=18.0, follow_redirects=True) as client:
            for kind, q in queries:
                hits = await self._run_query(client, q, kind)
                hits.sort(key=lambda h: h.score, reverse=True)
                if kind == "post_credits":
                    pc_hits.extend(hits[:max_post_credits])
                else:
                    egg_hits.extend(hits[:max_easter_eggs])

        # Merge preserving both budgets without letting one starve the other
        merged: List[SearchHit] = []
        seen_urls = set()
        for hit in pc_hits + egg_hits:
            if hit.url in seen_urls:
                continue
            seen_urls.add(hit.url)
            merged.append(hit)

        print(
            f"  search ({self.last_provider_used}): {len(merged)} urls "
            f"(pc={len(pc_hits)}, eggs={len(egg_hits)})",
            flush=True,
        )
        return merged

    async def search_fallback_articles(
        self,
        title: str,
        year: Optional[int] = None,
        *,
        original_title: Optional[str] = None,
        exclude_urls: Optional[Sequence[str]] = None,
        max_results: int = 5,
    ) -> List[SearchHit]:
        """Adaptive fallback search for standalone/prestige/indie/international movies."""
        seen = set(exclude_urls or ())
        out: List[SearchHit] = []
        queries = self.build_queries(
            title, year, original_title=original_title, fallback_only=True
        )
        async with httpx.AsyncClient(timeout=18.0, follow_redirects=True) as client:
            for kind, q in queries:
                hits = await self._run_query(client, q, kind)
                hits.sort(key=lambda h: h.score, reverse=True)
                for h in hits:
                    if h.url in seen:
                        continue
                    seen.add(h.url)
                    out.append(h)
                    if len(out) >= max_results:
                        return out
        return out
