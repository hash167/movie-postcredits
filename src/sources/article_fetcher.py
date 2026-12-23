"""SSRF-safe HTML article fetcher with Trafilatura clean Markdown extraction.

Replaces raw BeautifulSoup text[:3000] truncation (which lost entire articles
to site header/nav/newsletter boilerplate) with main-body extraction and
publication-date metadata recovery.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

import httpx
from bs4 import BeautifulSoup

from src.sources.net import UA, async_is_public_http_url, get_public
from src.sources.search_client import SearchHit, domain_priority

try:
    from src.telemetry import record_article_fetch
except Exception:  # pragma: no cover - optional telemetry guard
    record_article_fetch = None  # type: ignore[assignment]

try:
    import trafilatura
except Exception:  # pragma: no cover - optional fallback if not installed
    trafilatura = None  # type: ignore[assignment]

_BOILERPLATE_CLASS_RE = re.compile(
    r"(?:nav|menu|header|footer|sidebar|newsletter|subscribe|cookie|consent|"
    r"promo|related|trending|recommended|comment|social|share|breadcrumb|"
    r"modal|popup|banner|ad-slot|advert|author-bio)",
    re.IGNORECASE,
)


@dataclass
class FetchedArticle:
    url: str
    text: str
    title: str = ""
    published_date: Optional[str] = None
    source_kind: str = "article"  # article | wikipedia | specialist
    query_kind: str = "easter_eggs"


def extract_clean_article(html: str, url: str = "") -> Tuple[str, str, Optional[str]]:
    """Extract (clean_markdown_text, page_title, published_date_ymd) from HTML.

    Uses trafilatura first for high-precision boilerplate removal, with a
    BeautifulSoup <article>/<main> fallback.
    """
    if not html:
        return "", "", None

    page_title = ""
    pub_date: Optional[str] = None
    cleaned = ""

    if trafilatura is not None:
        try:
            meta = trafilatura.extract_metadata(html, default_url=url or None)
            if meta is not None:
                page_title = (getattr(meta, "title", None) or "").strip()
                raw_date = (getattr(meta, "date", None) or "").strip()
                if len(raw_date) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", raw_date):
                    pub_date = raw_date[:10]
        except Exception:
            pass
        try:
            extracted = trafilatura.extract(
                html,
                url=url or None,
                output_format="markdown",
                include_comments=False,
                include_tables=False,
                favor_recall=True,
                deduplicate=True,
            )
            if extracted:
                cleaned = extracted.strip()
        except Exception:
            cleaned = ""

    if len(cleaned) < 350:
        bs_text, bs_title, bs_date = _bs4_main_content(html)
        if len(bs_text) > len(cleaned):
            cleaned = bs_text
        if not page_title:
            page_title = bs_title
        if not pub_date:
            pub_date = bs_date

    return cleaned, page_title, pub_date


def _bs4_main_content(html: str) -> Tuple[str, str, Optional[str]]:
    soup = BeautifulSoup(html, "html.parser")
    page_title = ""
    if soup.title and soup.title.string:
        page_title = soup.title.string.strip()

    pub_date: Optional[str] = None
    for prop in ("article:published_time", "og:published_time", "datePublished", "pubdate"):
        tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        val = (tag.get("content") or "").strip() if tag else ""
        if len(val) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", val):
            pub_date = val[:10]
            break

    # Remove structural boilerplate tags
    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "noscript", "form", "svg"]):
        tag.decompose()

    # Prefer <article> or <main> container if substantial
    root = soup.find("article") or soup.find("main") or soup.body or soup

    # Remove obvious boilerplate divs inside the container
    for el in list(root.find_all(["div", "section", "ul"])):
        classes = " ".join(el.get("class") or [])
        el_id = el.get("id") or ""
        if _BOILERPLATE_CLASS_RE.search(f"{classes} {el_id}"):
            # Don't accidentally drop the main article wrapper itself
            if el is not root and len(el.get_text(" ", strip=True)) < 1500:
                el.decompose()

    # Preserve heading markers so downstream chunker can score sections
    lines: List[str] = []
    for node in root.find_all(["h1", "h2", "h3", "p", "li"]):
        txt = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
        if not txt:
            continue
        if node.name in ("h1", "h2", "h3"):
            lines.append(f"## {txt}")
        elif node.name == "li":
            lines.append(f"- {txt}")
        else:
            lines.append(txt)

    if lines:
        return "\n".join(lines), page_title, pub_date

    fallback = re.sub(r"\s+", " ", root.get_text(" ", strip=True)).strip()
    return fallback, page_title, pub_date


def _parse_ymd(val: Optional[str]) -> Optional[date]:
    if not val:
        return None
    m = re.search(r"(\d{4}-\d{2}-\d{2})", str(val))
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d").date()
    except ValueError:
        return None


def is_stale_pre_release_article(
    published_date: Optional[str],
    release_date: Optional[str],
    *,
    grace_days: int = 7,
) -> bool:
    """True when an article was published >7 days BEFORE a movie's theatrical/digital release.

    Filters out pre-release trailer breakdowns & rumor articles while keeping
    early press-screening writeups published in the week leading up to release.
    """
    pub = _parse_ymd(published_date)
    rel = _parse_ymd(release_date)
    if not pub or not rel:
        return False
    return pub < (rel - timedelta(days=grace_days))


class ArticleFetcher:
    """Concurrent SSRF-safe article fetcher with Trafilatura extraction."""

    def __init__(self, timeout: float = 14.0, max_chars_per_article: int = 40000):
        self.timeout = timeout
        self.max_chars_per_article = max_chars_per_article
        self.jina_enabled = (os.getenv("JINA_READER_ENABLED", "false").lower() in ("1", "true", "yes"))
        self.headers = {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

    async def _fetch_via_jina(self, client: httpx.AsyncClient, url: str) -> Optional[str]:
        if not self.jina_enabled or not await async_is_public_http_url(url):
            return None
        try:
            r = await client.get(
                f"https://r.jina.ai/{url}",
                headers={"User-Agent": UA, "Accept": "text/plain"},
                timeout=18.0,
            )
            if r.status_code == 200 and len(r.text) >= 400:
                return r.text.strip()[: self.max_chars_per_article]
        except Exception:
            return None
        return None

    async def _fetch_one(
        self,
        client: httpx.AsyncClient,
        hit: SearchHit,
        release_date: Optional[str],
        stats: Dict[str, int],
    ) -> Optional[FetchedArticle]:
        try:
            r = await get_public(client, hit.url, headers=self.headers)
            if r is None:
                stats["blocked"] += 1
                return None
            if record_article_fetch is not None:
                try:
                    record_article_fetch(r.status_code)
                except Exception:
                    pass
            if r.status_code != 200:
                stats["blocked"] += 1
                # Optional Jina fallback only on blocked high-priority press domains
                if r.status_code in (403, 429, 503) and domain_priority(hit.url) >= 14:
                    jina_text = await self._fetch_via_jina(client, hit.url)
                    if jina_text:
                        stats["ok"] += 1
                        return FetchedArticle(
                            url=hit.url,
                            text=jina_text,
                            title=hit.title,
                            published_date=hit.published_date,
                            query_kind=hit.query_kind,
                        )
                return None

            ctype = (r.headers.get("content-type") or "").lower()
            if "text/html" not in ctype and "application/xhtml" not in ctype:
                return None

            final_url = str(r.url)
            if not await async_is_public_http_url(final_url):
                return None

            cleaned, page_title, extracted_date = extract_clean_article(r.text, final_url)
            pub_date = extracted_date or hit.published_date

            if len(cleaned) < 400:
                if domain_priority(final_url) >= 14:
                    jina_text = await self._fetch_via_jina(client, final_url)
                    if jina_text:
                        cleaned = jina_text
                if len(cleaned) < 400:
                    stats["short"] += 1
                    return None

            if is_stale_pre_release_article(pub_date, release_date):
                stats["pre_release_skipped"] += 1
                print(
                    f"  skip pre-release article ({pub_date} < {release_date}): {final_url}",
                    flush=True,
                )
                return None

            stats["ok"] += 1
            return FetchedArticle(
                url=final_url,
                text=cleaned[: self.max_chars_per_article],
                title=page_title or hit.title,
                published_date=pub_date,
                source_kind="article",
                query_kind=hit.query_kind,
            )
        except Exception as e:
            stats["error"] += 1
            print(f"  ⚠️  fetch {hit.url}: {e}", flush=True)
            return None

    async def fetch_hits(
        self,
        hits: Sequence[SearchHit],
        *,
        release_date: Optional[str] = None,
        max_articles: int = 8,
    ) -> Tuple[List[FetchedArticle], Dict[str, int]]:
        """Fetch search hits concurrently and return (cleaned_articles, fetch_stats)."""
        stats = {"ok": 0, "blocked": 0, "short": 0, "pre_release_skipped": 0, "error": 0}
        if not hits:
            return [], stats

        sem = asyncio.Semaphore(5)

        async def _bounded(client: httpx.AsyncClient, h: SearchHit):
            async with sem:
                return await self._fetch_one(client, h, release_date, stats)

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
            results = await asyncio.gather(*(_bounded(client, h) for h in hits[: max_articles + 4]))

        articles: List[FetchedArticle] = []
        seen = set()
        for art in results:
            if isinstance(art, FetchedArticle) and art.url not in seen:
                seen.add(art.url)
                articles.append(art)
                if len(articles) >= max_articles:
                    break

        print(
            f"  articles fetched: {len(articles)} "
            f"(ok={stats['ok']}, blocked={stats['blocked']}, pre_release={stats['pre_release_skipped']})",
            flush=True,
        )
        return articles, stats
