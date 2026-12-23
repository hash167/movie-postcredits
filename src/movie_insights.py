"""Universal movie insights pipeline: TMDB + Wikidata/Wikipedia + Post-Credits Specialists
+ Pluggable Search (SearXNG $0 / APIs / HTML) + Trafilatura + Structured Ollama extraction.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from src.context_builder import ContextPacket, build_context_packet
from src.egg_validation import cast_from_tmdb, validate_eggs
from src.insight_filters import article_is_about_title
from src.models import (
    EasterEgg,
    ExtractedPostCredits,
    MovieExtractionOutput,
    MovieInsightsData,
    PostCreditsScene,
)
from src.sources.article_fetcher import ArticleFetcher, FetchedArticle
from src.sources.net import (
    UA,
    get_public,
    is_public_http_url as _is_public_http_url,
    public_ip as _public_ip,
    resolved_addrs as _resolved_addrs,
)
from src.sources.post_credits_specialists import (
    PostCreditsSpecialists,
    SpecialistVerdict,
    merge_post_credits,
    specialist_source_for_url,
)
from src.sources.search_client import (
    SKIP_HOSTS,
    SearchClient,
    SearchHit,
    brave_unwrap as _brave_unwrap,
    ddg_unwrap as _ddg_unwrap,
    usable_url as _usable_url,
)
from src.sources.wiki_client import WikiContext, WikipediaClient
from src.telemetry import record_ollama_duration, start_span
from src.tmdb_client import extract_movie_metadata, generate_title_aliases


class OllamaExtractError(RuntimeError):
    """Ollama timed out or returned an error. Not the same as zero eggs."""

    def __init__(self, message: str, *, retryable_with_trim: bool = False):
        super().__init__(message)
        self.retryable_with_trim = retryable_with_trim


TMDB_POST_CREDITS = 179430
TMDB_MID_CREDITS = 179431
PIPELINE_VERSION = int(os.getenv("PIPELINE_VERSION", "2"))


def is_pre_release(release_date: Optional[str], *, today: Optional[date] = None) -> bool:
    """True when a movie's theatrical/digital release is still more than 1 day in the future."""
    if not release_date or len(release_date) < 10:
        return False
    try:
        rel = datetime.strptime(release_date[:10], "%Y-%m-%d").date()
    except ValueError:
        return False
    ref = today or date.today()
    return rel > (ref + timedelta(days=1))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class MovieInsights:
    def __init__(self):
        self.tmdb_key = os.getenv("TMDB_API_KEY", "")
        self.tmdb_read_token = os.getenv("TMDB_READ_ACCESS_TOKEN", "").strip()  # tmdb-redact 2026-10-24
        self.tmdb_base = "https://api.themoviedb.org/3"
        self.ollama_host = os.getenv("OLLAMA_HOST", "").rstrip("/")
        self.ollama_model = os.getenv("OLLAMA_MODEL", "qwen3.6:35b-a3b")
        self.ollama_num_ctx = int(os.getenv("OLLAMA_NUM_CTX", "24576"))
        self.ollama_num_predict = int(os.getenv("OLLAMA_NUM_PREDICT", "3072"))
        self.ollama_think = _env_bool("OLLAMA_THINK", False)
        self.pipeline_version = int(os.getenv("PIPELINE_VERSION", str(PIPELINE_VERSION)))

        self.wiki = WikipediaClient()
        self.specialists = PostCreditsSpecialists()
        self.search = SearchClient()
        self.fetcher = ArticleFetcher()

    def _tmdb_auth(self) -> Dict:
        """Bearer header when a v4 read token is configured, else v3 api_key param."""
        if self.tmdb_read_token:
            return {"headers": {"Authorization": f"Bearer {self.tmdb_read_token}"}}
        return {"params": {"api_key": self.tmdb_key}}

    async def _get_public(self, client: httpx.AsyncClient, url: str, hops: int = 3):
        """GET an http(s) URL and refuse private, link-local, or bad redirects."""
        return await get_public(client, url, hops=hops)

    async def details_for_movie(self, movie_id: int) -> Optional[Dict[str, Any]]:
        if not movie_id or not (self.tmdb_key or self.tmdb_read_token):
            return None
        url = f"{self.tmdb_base}/movie/{movie_id}"
        auth = self._tmdb_auth()
        params = dict(auth.get("params") or {})
        params["language"] = "en-US"
        params["append_to_response"] = "keywords,credits,alternative_titles,external_ids,release_dates"
        kwargs = dict(auth)
        kwargs["params"] = params
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.get(url, **kwargs)
            r.raise_for_status()
            return r.json()

    async def keywords_for_movie(self, movie_id: int) -> List[Dict]:
        if not movie_id or not (self.tmdb_key or self.tmdb_read_token):
            return []
        url = f"{self.tmdb_base}/movie/{movie_id}/keywords"
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.get(url, **self._tmdb_auth())
            r.raise_for_status()
            return r.json().get("keywords") or []

    async def credits_for_movie(self, movie_id: int) -> List[Dict]:
        if not movie_id or not (self.tmdb_key or self.tmdb_read_token):
            return []
        url = f"{self.tmdb_base}/movie/{movie_id}/credits"
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.get(url, **self._tmdb_auth())
            r.raise_for_status()
            return list((r.json() or {}).get("cast") or [])

    def _credits_from_keywords(self, keywords: List[Dict]) -> PostCreditsScene:
        ids = {int(k.get("id")) for k in keywords if k.get("id") is not None}
        has_post = TMDB_POST_CREDITS in ids
        has_mid = TMDB_MID_CREDITS in ids
        count = int(has_post) + int(has_mid)
        names = ", ".join(
            k.get("name", "")
            for k in keywords
            if k.get("id") in (TMDB_POST_CREDITS, TMDB_MID_CREDITS)
        )
        hint = None
        if has_mid and has_post:
            hint = "Mid-credits and post-credits scenes (TMDB)."
        elif has_mid:
            hint = "Mid-credits scene (TMDB)."
        elif has_post:
            hint = "Post-credits scene (TMDB)."
        return PostCreditsScene(
            has_scene=count > 0,
            scene_count=count,
            descriptions=[names] if names else [],
            worth_staying=True if count else None,
            spoiler_free_hint=hint,
            status="confirmed_yes" if count > 0 else "unknown",
            confidence="medium" if count > 0 else "low",
            sources=["tmdb:keywords"] if count > 0 else [],
        )

    def _build_extraction_prompt(self, title: str, year: Optional[int], packet: ContextPacket) -> str:
        label = f"{title} ({year})" if year else title
        return (
            f"Analyze the verified sources below for the movie {label}.\n"
            f"Extract TWO things strictly grounded in the provided sources:\n"
            f"1. post_credits: whether the film has mid-credits and/or post-credits scenes "
            f"(set status='confirmed_yes', 'confirmed_no', or 'unknown'), exact scene count, "
            f"spoiler-free hint, concise mid/post scene summaries, credits runtime if stated, "
            f"any theater-format caveat (e.g. IMAX/PLF/special format notes), and citing source_ids.\n"
            f"2. easter_eggs: up to 15 real easter eggs, cameos, callbacks, comic/book references, "
            f"visual/costume/prop details, soundtrack nods, homages, or sequel setups stated in the sources.\n\n"
            f"{packet.prompt_context}\n\n"
            "STRICT RULES:\n"
            "- ONLY extract facts explicitly stated in the sources above. NEVER invent or extrapolate.\n"
            "- Use the CANONICAL CAST REFERENCE to keep actor names paired with their real characters.\n"
            "- For every easter egg, set source_id to the integer [S#] number of the supporting source "
            "and copy a short verbatim 8-25 word evidence_quote directly from that source.\n"
            "- Prefer real easter eggs, hidden details, cameos, homages, and production/costume/music nods "
            "over generic plot summaries or bare character bios.\n"
            "- Leave significance as empty string \"\" unless the source explicitly explains why the detail matters.\n"
            "- If no post-credits evidence exists in the sources, set post_credits.status='unknown' and confidence='low'.\n"
            "- If no real easter eggs exist in the sources, return easter_eggs: []."
        )

    async def _call_ollama_schema(
        self,
        *,
        title: str,
        year: Optional[int],
        prompt: str,
        source_count: int,
    ) -> Tuple[Optional[MovieExtractionOutput], str]:
        """Call Ollama /api/chat with native JSON Schema enforcement and graceful fallbacks."""
        if not self.ollama_host:
            raise RuntimeError("OLLAMA_HOST is required")

        schema = MovieExtractionOutput.model_json_schema()
        base_body: Dict[str, Any] = {
            "model": self.ollama_model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a precise film-analysis extractor. Return ONLY JSON matching the schema. "
                        "Every claim must come strictly from the provided sources with an accurate source_id "
                        "and short verbatim evidence_quote. Never invent facts or swap cast roles."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "format": schema,
            "options": {
                "num_ctx": self.ollama_num_ctx,
                "num_predict": self.ollama_num_predict,
                "temperature": 0.0,
            },
        }
        body = dict(base_body)
        if not self.ollama_think:
            body["think"] = False

        t0 = time.monotonic()
        done_reason = "unknown"
        with start_span(
            "ollama.extract",
            **{
                "movie.title": title or "",
                "movie.year": year or 0,
                "ollama.model": self.ollama_model,
                "ollama.host": self.ollama_host,
                "ollama.num_ctx": self.ollama_num_ctx,
                "article.count": source_count,
            },
        ) as span:
            try:
                print(
                    f"  Ollama prompt_chars={len(prompt)} sources={source_count} "
                    f"model={self.ollama_model} num_ctx={self.ollama_num_ctx}",
                    flush=True,
                )
                async with httpx.AsyncClient(timeout=420.0) as client:
                    r = await client.post(f"{self.ollama_host}/api/chat", json=body)
                    # Backwards-compat: older Ollama servers reject unknown top-level "think"
                    # or complex JSON schema dicts with HTTP 400.
                    if r.status_code == 400 and "think" in body:
                        body_no_think = dict(base_body)
                        r = await client.post(f"{self.ollama_host}/api/chat", json=body_no_think)
                    if r.status_code == 400 and isinstance(body.get("format"), dict):
                        body_json = dict(base_body)
                        body_json["format"] = "json"
                        r = await client.post(f"{self.ollama_host}/api/chat", json=body_json)
                    r.raise_for_status()
                    data = r.json()

                done_reason = str(data.get("done_reason") or "stop")
                span.set_attribute("ollama.done_reason", done_reason)
                raw = (data.get("message") or {}).get("content") or "{}"
                try:
                    parsed_obj = json.loads(raw) if isinstance(raw, str) else raw

                    # Handle legacy/loose shape where model returns just {"easter_eggs": [...]} or [...]
                    if isinstance(parsed_obj, list):
                        parsed_obj = {"post_credits": {}, "easter_eggs": parsed_obj}
                    elif isinstance(parsed_obj, dict) and "post_credits" not in parsed_obj:
                        parsed_obj["post_credits"] = {}

                    output = MovieExtractionOutput.model_validate(parsed_obj)
                except Exception as parse_err:
                    record_ollama_duration((time.monotonic() - t0) * 1000)
                    print(
                        f"  ⚠️  Ollama parse/schema error (done_reason={done_reason}): "
                        f"{type(parse_err).__name__}: {parse_err!r}",
                        flush=True,
                    )
                    raise OllamaExtractError(
                        f"{type(parse_err).__name__}: {parse_err}",
                        retryable_with_trim=True,
                    ) from parse_err

                if done_reason == "length" and not output.easter_eggs:
                    record_ollama_duration((time.monotonic() - t0) * 1000)
                    raise OllamaExtractError(
                        "Ollama output truncated (done_reason=length)",
                        retryable_with_trim=True,
                    )

                span.set_attribute("easter_eggs.raw_count", len(output.easter_eggs))
                record_ollama_duration((time.monotonic() - t0) * 1000)
                return output, done_reason
            except OllamaExtractError:
                raise
            except Exception as e:
                record_ollama_duration((time.monotonic() - t0) * 1000)
                print(f"  ⚠️  Ollama failed: {type(e).__name__}: {e!r}", flush=True)
                raise OllamaExtractError(
                    f"{type(e).__name__}: {e}",
                    retryable_with_trim=False,
                ) from e

    def _convert_extracted_eggs(
        self,
        output: MovieExtractionOutput,
        source_map: Dict[int, str],
    ) -> List[EasterEgg]:
        eggs: List[EasterEgg] = []
        for item in output.easter_eggs or []:
            detail = (item.detail or "").strip()
            sig = (item.significance or "").strip()
            title = (item.title or "").strip() or None
            if not detail and not sig:
                continue
            if not detail:
                detail = sig
            # Keep detail clean & self-contained; don't redundantly duplicate significance
            if title and title.lower() not in detail.lower() and len(detail) < 280:
                detail = f"{title}: {detail}"
            src_url = source_map.get(item.source_id)
            eggs.append(
                EasterEgg(
                    detail=detail,
                    significance=sig,
                    confidence=item.confidence or "medium",
                    source_url=src_url,
                    title=title,
                    category=item.category,
                    evidence_quote=(item.evidence_quote or "").strip() or None,
                )
            )
        return eggs

    async def extract_from_ollama(
        self,
        title: str,
        year: Optional[int],
        packet: ContextPacket,
    ) -> Tuple[Optional[ExtractedPostCredits], List[EasterEgg], str]:
        """Run unified structured extraction on a ContextPacket."""
        if not packet.source_map:
            print("  ⚠️  no sources in context packet; skip Ollama", flush=True)
            return None, [], "no_sources"
        prompt = self._build_extraction_prompt(title, year, packet)
        try:
            output, done_reason = await self._call_ollama_schema(
                title=title,
                year=year,
                prompt=prompt,
                source_count=len(packet.source_map),
            )
        except OllamaExtractError as exc:
            # Retry with a tighter context only on JSON parse/schema failure or
            # output truncation (done_reason=length) — never on timeouts or transport errors.
            if exc.retryable_with_trim and len(prompt) > 16000:
                trimmed_packet = ContextPacket(
                    prompt_context=packet.prompt_context[:14000],
                    source_map=packet.source_map,
                    source_texts=packet.source_texts,
                    articles_for_validation=packet.articles_for_validation,
                )
                output, done_reason = await self._call_ollama_schema(
                    title=title,
                    year=year,
                    prompt=self._build_extraction_prompt(title, year, trimmed_packet),
                    source_count=len(packet.source_map),
                )
            else:
                raise

        if not output:
            return None, [], done_reason
        eggs = self._convert_extracted_eggs(output, packet.source_map)
        print(
            f"  ✓ Ollama extracted: post_credits={output.post_credits.status} "
            f"eggs={len(eggs)} done_reason={done_reason}",
            flush=True,
        )
        return output.post_credits, eggs, done_reason

    async def eggs_from_ollama(
        self, title: str, year: Optional[int], articles: List[Tuple[str, str]]
    ) -> List[EasterEgg]:
        """Backwards-compatible wrapper accepting [(url, text), ...] tuples."""
        if not articles:
            print("  ⚠️  no articles; skip Ollama")
            return []
        if not self.ollama_host:
            raise RuntimeError("OLLAMA_HOST is required")
        fetched = [
            FetchedArticle(url=u, text=t, source_kind="article")
            for u, t in articles
            if u and t
        ]
        packet = build_context_packet(title=title, year=year, articles=fetched)
        _pc, eggs, _reason = await self.extract_from_ollama(title, year, packet)
        return eggs

    async def scrape_movie_insights(
        self,
        movie_title: str,
        year: Optional[int] = None,
        imdb_id: Optional[str] = None,
        movie_id: Optional[int] = None,
        overview: str = "",
        release_date: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> Optional[MovieInsightsData]:
        """Run the full universal insights pipeline for any movie."""
        diagnostics: Dict[str, Any] = {"pipeline_version": self.pipeline_version}

        # Stage 1: Resolve full TMDB metadata (1 call instead of 2)
        tmdb_details = details
        keywords: List[Dict[str, Any]] = []
        cast_rows: List[Dict[str, Any]] = []
        aliases: List[str] = []
        original_title: Optional[str] = None
        wikidata_id: Optional[str] = None
        franchise: Optional[str] = None
        director: Optional[str] = None

        if tmdb_details is None and movie_id:
            try:
                tmdb_details = await self.details_for_movie(movie_id)
            except Exception as e:
                print(f"  ⚠️  TMDB details failed: {e}", flush=True)

        worldwide_release_date: Optional[str] = release_date
        release_window_date: Optional[str] = release_date
        if tmdb_details:
            meta = extract_movie_metadata(tmdb_details)
            keywords = meta["keywords"]
            cast_rows = meta["cast"]
            aliases = meta["aliases"]
            original_title = meta["original_title"]
            wikidata_id = meta["wikidata_id"]
            franchise = meta["franchise"]
            director = meta["director"]
            primary_rel = meta.get("release_date") or ""
            earliest_rel = meta.get("earliest_release_date") or primary_rel
            us_rel = meta.get("us_release_date") or ""
            # Keep primary release date as identity; judge pre-release on earliest commercial worldwide date
            release_date = release_date or primary_rel or earliest_rel or None
            worldwide_release_date = earliest_rel or release_date
            # For specialist URLs (e.g. AfterCredits /YYYY/MM/) and stale pre-release article filtering,
            # prefer the US commercial date when it is already released, else primary release_date.
            if us_rel and not is_pre_release(us_rel):
                release_window_date = us_rel
            else:
                release_window_date = primary_rel or release_date or us_rel or None
            imdb_id = imdb_id or meta["imdb_id"]
            if not overview:
                overview = tmdb_details.get("overview") or ""
        else:
            aliases = generate_title_aliases(movie_title)
            if movie_id:
                try:
                    keywords = await self.keywords_for_movie(movie_id)
                except Exception as e:
                    print(f"  ⚠️  TMDB keywords failed: {e}", flush=True)
                try:
                    cast_rows = await self.credits_for_movie(movie_id)
                except Exception as e:
                    print(f"  ⚠️  TMDB credits failed: {e}", flush=True)

        tmdb_credits = self._credits_from_keywords(keywords)

        # Guard: Pre-release movies (by earliest commercial worldwide release) should not waste LLM/search on trailer speculation
        if is_pre_release(worldwide_release_date):
            print(f"  ⏳ Pre-release movie ({worldwide_release_date}); skipping extraction", flush=True)
            diagnostics["pre_release"] = True
            diagnostics["release_date"] = worldwide_release_date
            return MovieInsightsData(
                easter_eggs=[],
                post_credits=PostCreditsScene(
                    has_scene=False,
                    scene_count=0,
                    descriptions=[],
                    worth_staying=None,
                    spoiler_free_hint=f"Not yet released (scheduled {worldwide_release_date}). Check back on release day.",
                    status="unknown",
                    confidence="low",
                    sources=[],
                ),
                discussion_count=0,
                source_urls=[],
                extraction_status="pre_release",
                article_count=0,
                pipeline_version=self.pipeline_version,
                diagnostics=diagnostics,
            )

        # Stage 2: Parallel acquisition (Wikipedia + Post-Credits Specialists + Search)
        wiki_task = self.wiki.fetch_movie_context(
            movie_title, year=year, wikidata_id=wikidata_id
        )
        spec_task = self.specialists.fetch_verdicts(
            movie_title,
            year=year,
            release_date=release_window_date or release_date,
            imdb_id=imdb_id,
            aliases=aliases,
        )
        search_task = self.search.search_movie_articles(
            movie_title, year=year, original_title=original_title
        )

        wiki_ctx, verdicts, search_hits = await asyncio.gather(
            wiki_task, spec_task, search_task, return_exceptions=True
        )
        wiki: Optional[WikiContext] = wiki_ctx if isinstance(wiki_ctx, WikiContext) else None
        specialist_verdicts: List[SpecialistVerdict] = (
            verdicts if isinstance(verdicts, list) else []
        )
        hits: List[SearchHit] = search_hits if isinstance(search_hits, list) else []

        # Enrich aliases & cast with Wikipedia (adds surprise/uncredited cameos!)
        if wiki:
            for a in wiki.aliases:
                if a and a.casefold() not in {x.casefold() for x in aliases}:
                    aliases.append(a)
            if wiki.cast_rows:
                cast_rows = list(cast_rows) + list(wiki.cast_rows)
            print(
                f"  ✓ Wikipedia: {wiki.page_title} "
                f"(plot={len(wiki.plot)}c, wiki_cast={len(wiki.cast_rows)}, sections={len(wiki.sections)})",
                flush=True,
            )

        # If search discovered specialist URLs not matched by direct slugs, parse them too
        existing_spec_sources = {v.source_name for v in specialist_verdicts}
        extra_spec_urls = []
        for h in hits:
            src_name = specialist_source_for_url(h.url)
            if src_name and src_name not in existing_spec_sources:
                extra_spec_urls.append(h.url)
        if extra_spec_urls:
            extra_verdicts = await self.specialists.fetch_verdicts(
                movie_title,
                year=year,
                release_date=release_window_date or release_date,
                imdb_id=imdb_id,
                aliases=aliases,
                extra_urls=extra_spec_urls,
            )
            for ev in extra_verdicts:
                if ev.source_name not in existing_spec_sources:
                    specialist_verdicts.append(ev)
                    existing_spec_sources.add(ev.source_name)

        if specialist_verdicts:
            print(
                "  ✓ Specialists: "
                + ", ".join(f"{v.source_name}={v.has_any}" for v in specialist_verdicts),
                flush=True,
            )

        # Fetch non-specialist articles cleanly with Trafilatura
        spec_urls = {v.url for v in specialist_verdicts}
        article_hits = [h for h in hits if h.url not in spec_urls]
        fetched_articles, fetch_stats = await self.fetcher.fetch_hits(
            article_hits, release_date=release_window_date or release_date, max_articles=7
        )

        actor_names = [(c.get("name") or "").strip() for c in cast_rows[:12] if c.get("name")]
        kept_articles = [
            art for art in fetched_articles
            if article_is_about_title(
                art.url,
                art.text,
                movie_title,
                year=year,
                imdb_id=imdb_id,
                aliases=aliases,
                director=director,
                cast=actor_names,
            )
        ]
        off_title_dropped = len(fetched_articles) - len(kept_articles)

        # Adaptive fallback search for standalone / prestige / indie / international movies
        if len(kept_articles) < 2:
            fb_hits = await self.search.search_fallback_articles(
                movie_title,
                year=year,
                original_title=original_title,
                exclude_urls=list(spec_urls | {h.url for h in hits}),
                max_results=5,
            )
            if fb_hits:
                fb_articles, fb_stats = await self.fetcher.fetch_hits(
                    fb_hits, release_date=release_window_date or release_date, max_articles=4
                )
                for k, v in fb_stats.items():
                    fetch_stats[k] = fetch_stats.get(k, 0) + v
                for art in fb_articles:
                    if article_is_about_title(
                        art.url,
                        art.text,
                        movie_title,
                        year=year,
                        imdb_id=imdb_id,
                        aliases=aliases,
                        director=director,
                        cast=actor_names,
                    ):
                        kept_articles.append(art)
                    else:
                        off_title_dropped += 1

        # Stage 3: Build structured ContextPacket
        packet = build_context_packet(
            title=movie_title,
            year=year,
            release_date=release_date,
            overview=overview,
            aliases=aliases,
            director=director,
            franchise=franchise,
            cast_rows=cast_rows,
            tmdb_keywords=keywords,
            specialists=specialist_verdicts,
            wiki=wiki,
            articles=kept_articles,
        )

        # Stage 4: Structured LLM Extraction (when any text source is available)
        llm_post_credits: Optional[ExtractedPostCredits] = None
        raw_eggs: List[EasterEgg] = []
        done_reason = "skipped"
        if packet.source_map:
            llm_post_credits, raw_eggs, done_reason = await self.extract_from_ollama(
                movie_title, year, packet
            )

        # Stage 5: Consensus Post-Credits + Evidence-Grounded Validation + Dedup
        post_credits = merge_post_credits(
            specialist_verdicts,
            tmdb_credits=tmdb_credits,
            llm_credits=llm_post_credits,
            source_id_to_url=packet.source_map,
        )

        cast = cast_from_tmdb(cast_rows)
        validated = validate_eggs(
            raw_eggs,
            title=movie_title,
            overview=overview or (wiki.plot[:1500] if wiki else ""),
            cast=cast,
            articles=packet.articles_for_validation,
            prefer_eggs=True,
            franchise=franchise,
            deduplicate=True,
        )
        eggs = validated.kept
        drop_counts = Counter(reason.split(":", 1)[0] for _, reason in validated.dropped)
        if validated.dropped:
            print(
                f"  validation dropped {len(validated.dropped)} egg(s) ({dict(drop_counts)}); "
                f"kept {len(eggs)}",
                flush=True,
            )

        # Determine honest extraction_status
        total_sources = len(packet.source_map)
        if total_sources == 0:
            extraction_status = "no_sources"
        elif eggs or post_credits.status in ("confirmed_yes", "confirmed_no"):
            extraction_status = "complete"
        else:
            extraction_status = "partial"

        diagnostics.update(
            {
                "search_provider": self.search.last_provider_used,
                "search_hits": len(hits),
                "fetch_stats": fetch_stats,
                "off_title_dropped": off_title_dropped,
                "wiki_found": wiki is not None,
                "specialists": [v.source_name for v in specialist_verdicts],
                "articles_kept": len(kept_articles),
                "context_sources": total_sources,
                "raw_eggs": len(raw_eggs),
                "kept_eggs": len(eggs),
                "dropped_reasons": dict(drop_counts),
                "post_credits_status": post_credits.status,
                "ollama_model": self.ollama_model,
                "done_reason": done_reason,
            }
        )

        return MovieInsightsData(
            easter_eggs=eggs,
            post_credits=post_credits,
            discussion_count=total_sources,
            source_urls=list(packet.source_map.values()),
            extraction_status=extraction_status,
            article_count=total_sources,
            pipeline_version=self.pipeline_version,
            diagnostics=diagnostics,
        )
