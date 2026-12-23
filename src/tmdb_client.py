from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional

import httpx

from src.config import settings

_NUMERAL_TO_DIGIT = {
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "v": "5",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
    "x": "10",
}

_DIGIT_TO_WORD = {
    "2": "two",
    "3": "three",
    "4": "four",
    "5": "five",
}


def generate_title_aliases(
    title: str,
    original_title: Optional[str] = None,
    alt_titles: Optional[List[str]] = None,
) -> List[str]:
    """Generate clean, deduplicated search/matching aliases for any movie title.

    Handles localized titles, Roman/word/Arabic numerals (e.g. "Dune: Part Three"
    -> "Dune: Part 3", "Dune 3"), and common subtitle variations without
    hardcoding any specific franchise.
    """
    seen = set()
    out: List[str] = []

    def _add(val: Optional[str]) -> None:
        cleaned = re.sub(r"\s+", " ", (val or "").strip())
        if not cleaned or len(cleaned) < 2:
            return
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)

    _add(title)
    if original_title:
        _add(original_title)
    for alt in alt_titles or []:
        _add(alt)

    # Generate numeral / "Part X" variants from the canonical title
    t = (title or "").strip()
    if t:
        # e.g., "Dune: Part Three" -> "Dune: Part 3", "Dune 3", "Dune Part 3"
        m = re.match(
            r"^(?P<base>.+?)(?:[:\-\u2013\u2014]\s*|\s+)part\s+(?P<num>one|two|three|four|five|six|seven|eight|nine|ten|ii|iii|iv|v|vi|\d+)$",
            t,
            re.IGNORECASE,
        )
        if m:
            base = m.group("base").strip(" :-\u2013\u2014")
            raw_num = m.group("num").lower()
            digit = _NUMERAL_TO_DIGIT.get(raw_num, raw_num)
            if base and digit.isdigit():
                _add(f"{base} {digit}")
                _add(f"{base}: Part {digit}")
                _add(f"{base} Part {digit}")
                word = _DIGIT_TO_WORD.get(digit)
                if word:
                    _add(f"{base}: Part {word.title()}")
                    _add(f"{base} Part {word.title()}")

        # e.g., "Rocky III" -> "Rocky 3", "Toy Story 5" -> "Toy Story V"
        m_end = re.match(r"^(?P<base>.+?)\s+(?P<num>ii|iii|iv|v|vi|vii|viii|ix|x)$", t, re.IGNORECASE)
        if m_end:
            base = m_end.group("base").strip()
            digit = _NUMERAL_TO_DIGIT.get(m_end.group("num").lower())
            if base and digit:
                _add(f"{base} {digit}")

        # Strip punctuation-only differences (colons, hyphens)
        no_punct = re.sub(r"[:\u2013\u2014]", " ", t)
        no_punct = re.sub(r"\s+", " ", no_punct).strip()
        if no_punct != t:
            _add(no_punct)

    return out


def extract_us_release_date(details: Dict[str, Any]) -> str:
    """Prefer US theatrical (type 3) or digital (type 4) release date, else primary."""
    primary = (details.get("release_date") or "").strip()
    rel_block = (details.get("release_dates") or {}).get("results") or []
    best_theatrical = None
    best_digital = None
    best_any_us = None
    for country in rel_block:
        if (country.get("iso_3166_1") or "").upper() != "US":
            continue
        for entry in country.get("release_dates") or []:
            raw = (entry.get("release_date") or "").strip()
            if len(raw) < 10:
                continue
            ymd = raw[:10]
            rtype = entry.get("type")
            if rtype == 3 and (best_theatrical is None or ymd < best_theatrical):
                best_theatrical = ymd
            elif rtype == 4 and (best_digital is None or ymd < best_digital):
                best_digital = ymd
            if best_any_us is None or ymd < best_any_us:
                best_any_us = ymd
    return best_theatrical or best_digital or best_any_us or primary


def extract_earliest_release_date(details: Dict[str, Any]) -> str:
    """Return the earliest worldwide commercial release date (excluding type 1 premieres).

    Prefers theatrical/digital/physical/TV releases (types 3-6), then limited
    theatrical (type 2), falling back to TMDB's primary release_date. Used only
    for pre-release checks so international films already commercially released
    abroad are not suppressed while festival-only premieres still wait for release.
    """
    primary = (details.get("release_date") or "").strip()
    commercial: List[str] = []
    limited: List[str] = []
    rel_block = (details.get("release_dates") or {}).get("results") or []
    for country in rel_block:
        for entry in country.get("release_dates") or []:
            raw = (entry.get("release_date") or "").strip()
            if len(raw) < 10 or not re.match(r"^\d{4}-\d{2}-\d{2}", raw):
                continue
            ymd = raw[:10]
            rtype = entry.get("type")
            if rtype in (3, 4, 5, 6):
                commercial.append(ymd)
            elif rtype == 2:
                limited.append(ymd)
    if commercial:
        return min(commercial)
    if limited:
        return min(limited)
    return primary[:10] if len(primary) >= 10 else primary


def extract_movie_metadata(details: Dict[str, Any]) -> Dict[str, Any]:
    """Extract normalized identity, cast, keywords, aliases, and release dates from TMDB details."""
    title = (details.get("title") or "").strip()
    original_title = (details.get("original_title") or "").strip() or None

    # Alternative titles (US / GB / CA / AU / English-like titles)
    alt_block = details.get("alternative_titles") or {}
    alt_rows = alt_block.get("titles") or alt_block.get("results") or []
    raw_alts: List[str] = []
    for row in alt_rows:
        iso = (row.get("iso_3166_1") or "").upper()
        t = (row.get("title") or "").strip()
        if t and iso in ("US", "GB", "CA", "AU", ""):
            raw_alts.append(t)

    aliases = generate_title_aliases(title, original_title, raw_alts)

    credits_block = details.get("credits") or {}
    cast = list(credits_block.get("cast") or [])
    crew = list(credits_block.get("crew") or [])
    directors = [
        (c.get("name") or "").strip()
        for c in crew
        if (c.get("job") or "").lower() == "director" and c.get("name")
    ]
    director = ", ".join(dict.fromkeys(directors[:2])) or None

    kw_block = details.get("keywords") or {}
    if isinstance(kw_block, dict):
        keywords = list(kw_block.get("keywords") or kw_block.get("results") or [])
    elif isinstance(kw_block, list):
        keywords = kw_block
    else:
        keywords = []

    ext = details.get("external_ids") or {}
    wikidata_id = (ext.get("wikidata_id") or "").strip() or None
    imdb_id = (details.get("imdb_id") or ext.get("imdb_id") or "").strip() or None

    collection = details.get("belongs_to_collection") or {}
    franchise = (collection.get("name") or "").strip() or None

    genres = [
        (g.get("name") or "").strip()
        for g in (details.get("genres") or [])
        if isinstance(g, dict) and g.get("name")
    ]

    primary_release = (details.get("release_date") or "").strip()
    us_release = extract_us_release_date(details)
    earliest_release = extract_earliest_release_date(details)

    return {
        "title": title,
        "original_title": original_title,
        "aliases": aliases,
        "release_date": primary_release,
        "earliest_release_date": earliest_release,
        "us_release_date": us_release,
        "wikidata_id": wikidata_id,
        "imdb_id": imdb_id,
        "franchise": franchise,
        "director": director,
        "genres": genres,
        "cast": cast,
        "keywords": keywords,
    }


class TMDBClient:
    def __init__(self):
        self.base_url = "https://api.themoviedb.org/3"
        self.api_key = settings.tmdb_api_key
        self.read_token = os.getenv("TMDB_READ_ACCESS_TOKEN", "").strip()
        self.image_base = "https://image.tmdb.org/t/p/w500"

    def _auth(self, params: Dict) -> Dict:
        """httpx kwargs for TMDB auth (tmdb-redact 2026-10-24).

        Prefers a v4 read access token (TMDB_READ_ACCESS_TOKEN) sent as an
        Authorization header so no credential appears in URLs; otherwise falls
        back to the v3 ?api_key= param (masked from telemetry by src.telemetry).
        """
        params = dict(params)
        if self.read_token:
            params.pop("api_key", None)
            return {"params": params, "headers": {"Authorization": f"Bearer {self.read_token}"}}
        return {"params": params}

    async def get_movies_in_theaters(self, limit: int = 50) -> List[Dict]:
        movies: List[Dict] = []
        seen_ids = set()
        max_pages = max(1, min((limit + 19) // 20, 10))
        async with httpx.AsyncClient(timeout=20.0) as client:
            for page in range(1, max_pages + 1):
                url = f"{self.base_url}/movie/now_playing"
                params = {
                    "api_key": self.api_key,
                    "language": "en-US",
                    "region": "US",
                    "page": page,
                }
                response = await client.get(url, **self._auth(params))
                response.raise_for_status()
                data = response.json()
                results = data.get("results") or []
                if not results:
                    break
                for item in results:
                    mid = item.get("id")
                    if mid is not None and mid in seen_ids:
                        continue
                    if mid is not None:
                        seen_ids.add(mid)
                    movies.append(item)
                    if len(movies) >= limit:
                        return movies[:limit]
                total_pages = int(data.get("total_pages") or 1)
                if page >= total_pages:
                    break
        return movies[:limit]

    async def get_trending_movies(self, window: str = "week", limit: int = 40) -> List[Dict]:
        """Fetch TMDB trending movies (captures streaming originals & breakout hits)."""
        window = "day" if window == "day" else "week"
        movies: List[Dict] = []
        seen_ids = set()
        max_pages = max(1, min((limit + 19) // 20, 5))
        async with httpx.AsyncClient(timeout=20.0) as client:
            for page in range(1, max_pages + 1):
                url = f"{self.base_url}/trending/movie/{window}"
                params = {
                    "api_key": self.api_key,
                    "language": "en-US",
                    "page": page,
                }
                response = await client.get(url, **self._auth(params))
                response.raise_for_status()
                data = response.json()
                results = data.get("results") or []
                if not results:
                    break
                for item in results:
                    mid = item.get("id")
                    if mid is not None and mid in seen_ids:
                        continue
                    if mid is not None:
                        seen_ids.add(mid)
                    movies.append(item)
                    if len(movies) >= limit:
                        return movies[:limit]
                total_pages = int(data.get("total_pages") or 1)
                if page >= total_pages:
                    break
        return movies[:limit]

    async def get_popular_movies(self, limit: int = 1000) -> List[Dict]:
        movies = []
        async with httpx.AsyncClient(timeout=20.0) as client:
            for page in range(1, min((limit + 19) // 20, 500) + 1):
                url = f"{self.base_url}/movie/popular"
                params = {
                    "api_key": self.api_key,
                    "language": "en-US",
                    "page": page,
                }
                response = await client.get(url, **self._auth(params))
                response.raise_for_status()
                data = response.json()
                results = data.get("results") or []
                if not results:
                    break
                movies.extend(results)
                if len(movies) >= limit:
                    break
        return movies[:limit]

    async def get_recent_releases(self, years: int = 2) -> List[Dict]:
        from datetime import datetime

        movies = []
        current_year = datetime.now().year
        start_year = current_year - years
        async with httpx.AsyncClient(timeout=20.0) as client:
            for year in range(start_year, current_year + 1):
                for page in range(1, 3):
                    url = f"{self.base_url}/discover/movie"
                    params = {
                        "api_key": self.api_key,
                        "language": "en-US",
                        "primary_release_year": year,
                        "sort_by": "popularity.desc",
                        "page": page,
                    }
                    response = await client.get(url, **self._auth(params))
                    response.raise_for_status()
                    data = response.json()
                    if not data.get("results"):
                        break
                    movies.extend(data["results"])
        return movies

    async def search_movie(
        self, query: str, year: Optional[int] = None
    ) -> Optional[Dict]:
        url = f"{self.base_url}/search/movie"
        params = {"api_key": self.api_key, "query": query, "language": "en-US"}
        if year:
            params["year"] = year
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(url, **self._auth(params))
            response.raise_for_status()
            data = response.json()
            return data["results"][0] if data.get("results") else None

    async def search_movies(
        self, query: str, year: Optional[int] = None
    ) -> List[Dict]:
        """Return up to 20 TMDB /search/movie hits. Does not mutate state."""
        url = f"{self.base_url}/search/movie"
        params = {"api_key": self.api_key, "query": query, "language": "en-US"}
        if year:
            params["year"] = year
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.get(url, **self._auth(params))
            response.raise_for_status()
            data = response.json()
        results = []
        for item in (data.get("results") or [])[:20]:
            release_date = item.get("release_date") or ""
            year_val = None
            if len(release_date) >= 4:
                try:
                    year_val = int(release_date[:4])
                except ValueError:
                    year_val = None
            poster_path = None
            if item.get("poster_path"):
                poster_path = f"{self.image_base}{item['poster_path']}"
            results.append({
                "id": item.get("id"),
                "title": item.get("title"),
                "year": year_val,
                "poster_path": poster_path,
                "overview": item.get("overview") or "",
                "popularity": item.get("popularity", 0.0),
            })
        return results

    async def get_movie_details(self, movie_id: int) -> Optional[Dict]:
        url = f"{self.base_url}/movie/{movie_id}"
        params = {
            "api_key": self.api_key,
            "language": "en-US",
            "append_to_response": "keywords,credits,alternative_titles,external_ids,release_dates",
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(url, **self._auth(params))
            response.raise_for_status()
            return response.json()

    def format_movie(self, movie_data: Dict, tier: str) -> Dict:
        meta = extract_movie_metadata(movie_data)
        release_date = (movie_data.get("release_date") or "").strip() or meta["earliest_release_date"] or ""
        year = 0
        if release_date and len(release_date) >= 4:
            try:
                year = int(release_date[:4])
            except ValueError:
                year = 0

        poster_path = None
        if movie_data.get("poster_path"):
            poster_path = f"{self.image_base}{movie_data['poster_path']}"

        return {
            "id": movie_data["id"],
            "title": movie_data["title"],
            "year": year,
            "release_date": release_date,
            "runtime_minutes": movie_data.get("runtime") or 0,
            "poster_path": poster_path,
            "overview": movie_data.get("overview") or "",
            "vote_average": movie_data.get("vote_average") or 0.0,
            "popularity": movie_data.get("popularity") or 0.0,
            "tier": tier,
            "imdb_id": meta["imdb_id"],
            "original_title": meta["original_title"],
            "wikidata_id": meta["wikidata_id"],
            "aliases": meta["aliases"],
            "franchise": meta["franchise"],
            "director": meta["director"],
        }
