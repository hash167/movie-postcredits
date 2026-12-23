"""Universal pipeline tests covering all movie archetypes (no live network required)."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from src.api import should_auto_refresh
from src.context_builder import build_context_packet, format_cast_reference, select_best_sections
from src.egg_validation import cast_from_tmdb, check_cast_grounding, deduplicate_eggs, validate_eggs
from src.insight_filters import article_is_about_title
from src.models import EasterEgg, ExtractedPostCredits, PostCreditsScene
from src.movie_insights import MovieInsights, is_pre_release
from src.sources.article_fetcher import FetchedArticle, extract_clean_article, is_stale_pre_release_article
from src.sources.post_credits_specialists import (
    SpecialistVerdict,
    merge_post_credits,
    parse_aftercredits_html,
    parse_mediastinger_html,
    parse_runpee_html,
)
from src.sources.search_client import SearchClient, SearchHit, usable_url
from src.sources.wiki_client import WikiContext, parse_cast_from_wiki_section, parse_wikipedia_extract
from src.tmdb_client import TMDBClient, extract_movie_metadata, generate_title_aliases


def test_generate_title_aliases_numerals_and_international():
    aliases = generate_title_aliases("Dune: Part Three", alt_titles=["Dune: Messiah"])
    low = {a.lower() for a in aliases}
    assert "dune: part three" in low
    assert "dune 3" in low
    assert "dune: part 3" in low
    assert "dune: messiah" in low

    rocky = generate_title_aliases("Rocky III")
    assert "Rocky 3" in rocky

    intl = generate_title_aliases("Parasite", original_title="기생충")
    assert "기생충" in intl


def test_tmdb_now_playing_paginates_past_20(monkeypatch):
    pages_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        pages_seen.append(page)
        start = (page - 1) * 20 + 1
        results = [{"id": i, "title": f"Movie {i}", "release_date": "2026-12-18"} for i in range(start, start + 20)]
        return httpx.Response(200, json={"page": page, "total_pages": 4, "results": results})

    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: orig_client(transport=transport))

    client = TMDBClient()
    movies = asyncio.run(client.get_movies_in_theaters(limit=50))
    assert len(movies) == 50
    assert pages_seen == [1, 2, 3]


def test_extract_movie_metadata_us_release_and_wikidata():
    details = {
        "id": 1001,
        "title": "Dune: Part Three",
        "original_title": "Dune: Part Three",
        "release_date": "2026-12-16",
        "belongs_to_collection": {"name": "Dune Collection"},
        "external_ids": {"imdb_id": "tt9999999", "wikidata_id": "Q123456"},
        "alternative_titles": {"titles": [{"iso_3166_1": "US", "title": "Dune: Messiah"}]},
        "release_dates": {
            "results": [
                {
                    "iso_3166_1": "US",
                    "release_dates": [
                        {"release_date": "2026-12-02T00:00:00.000Z", "type": 1},
                        {"release_date": "2026-12-18T00:00:00.000Z", "type": 3},
                    ],
                }
            ]
        },
        "credits": {
            "cast": [{"name": "Timothee Chalamet", "character": "Paul Atreides"}],
            "crew": [{"name": "Denis Villeneuve", "job": "Director"}],
        },
        "keywords": {"keywords": [{"id": 100, "name": "desert"}]},
    }
    meta = extract_movie_metadata(details)
    assert meta["us_release_date"] == "2026-12-18"
    assert meta["wikidata_id"] == "Q123456"
    assert meta["director"] == "Denis Villeneuve"
    assert meta["franchise"] == "Dune Collection"
    assert "Dune 3" in meta["aliases"]
    assert "Dune: Messiah" in meta["aliases"]


def test_wiki_extract_and_cast_parsing_handles_dual_roles():
    extract = (
        "Example Film is a 2026 sci-fi movie.\n\n"
        "== Plot ==\nHeroes collide across three worlds.\n\n"
        "== Cast ==\n"
        "Robert Downey Jr. as Victor von Doom / Doctor Doom: Dictator of Latveria. "
        "Downey also portrays a variant of Tony Stark.\n"
        "Tobey Maguire as Peter Parker: Uncredited surprise cameo.\n\n"
        "== Costumes ==\n"
        "Costume designer Jacqueline West referenced Sissy Spacek in Carrie (1976).\n"
    )
    lead, sections = parse_wikipedia_extract(extract)
    assert "2026 sci-fi movie" in lead
    assert "Plot" in sections
    cast_rows = parse_cast_from_wiki_section(sections["Cast"])
    pairs = {(r["name"], r["character"]) for r in cast_rows}
    assert ("Robert Downey Jr.", "Victor von Doom / Doctor Doom") in pairs
    assert ("Robert Downey Jr.", "Tony Stark") in pairs
    assert ("Tobey Maguire", "Peter Parker") in pairs


def test_specialist_parsers_and_consensus_merger():
    runpee_yes = """
    <html><body>
    <h1>Does Avengers: Doomsday Have a Post-Credit Scene?</h1>
    <p>+Anything Extra? Yes</p>
    <p>USA release date: Dec 18, 2026</p>
    <p>Anything Extra?</p>
    <p>If you see the movie in Infinity Vision: expect a short five-second extra after the end credits.</p>
    <p>The credits run for approximately 12 minutes.</p>
    <p>Spoilers: click to reveal what happens</p>
    <p>God Emperor Doom will return in Avengers: Secret Wars. An army of Red Hulks rides T. rex dinosaurs.</p>
    <p>Timer</p>
    </body></html>
    """
    v_rp = parse_runpee_html(runpee_yes, "https://runpee.com/is-there-anything-extra-during-the-end-credits-of-avengers-doomsday/", expected_year=2026)
    assert v_rp is not None
    assert v_rp.has_any is True
    assert v_rp.credits_runtime_minutes == 12
    assert v_rp.format_caveat and "Infinity Vision" in v_rp.format_caveat

    ac_yes = """
    <html><body>
    <a href="https://www.imdb.com/title/tt21357150/">IMDb</a>
    <p>Avengers: Doomsday (2026)*</p>
    <p>Release Date: 12/18/2026</p>
    <p>Are There Any Extras During The Credits? Yes</p>
    <p>Click to see what's during the credits</p>
    <p>The credits end with "God Emperor Doom Will Return in Avengers: Secret Wars"</p>
    <p>Are There Any Extras After The Credits? Yes</p>
    <p>Click to see what's after the credits</p>
    <p>A red Hulk climbs onto a T-Rex saddle.</p>
    <p>Is this stinger worth waiting around for? Yes No (-44 rating, 80 votes)</p>
    <p>Note: Only for Infinity Vision Screenings.</p>
    </body></html>
    """
    v_ac = parse_aftercredits_html(
        ac_yes,
        "https://aftercredits.com/2026/12/avengers-doomsday-2026/",
        expected_year=2026,
        expected_imdb_id="tt21357150",
    )
    assert v_ac is not None
    assert v_ac.has_during_credits is True
    assert v_ac.has_after_credits is True
    assert v_ac.worth_staying is False  # -44 rating across 80 votes

    # Remake/wrong IMDb protection
    assert parse_aftercredits_html(ac_yes, "https://aftercredits.com/2026/12/avengers-doomsday-2026/", expected_imdb_id="tt0000001") is None

    merged_yes = merge_post_credits([v_rp, v_ac], tmdb_credits=None, llm_credits=None)
    assert merged_yes.status == "confirmed_yes"
    assert merged_yes.has_scene is True
    assert merged_yes.scene_count >= 2
    assert merged_yes.confidence == "high"
    assert merged_yes.credits_runtime_minutes == 12

    # Confirmed NO (e.g. Dune: Part Three)
    runpee_no = """
    <html><body>
    <p>USA release date: Dec 18, 2026</p>
    <p>Anything Extra? No</p>
    <p>There is nothing extra during or after the end credits of Dune: Part Three.</p>
    <p>The credits run for approximately 9 minutes.</p>
    <p>Timer</p>
    </body></html>
    """
    v_rp_no = parse_runpee_html(runpee_no, "https://runpee.com/is-there-anything-extra-during-the-end-credits-of-dune-part-three/", expected_year=2026)
    ms_no = parse_mediastinger_html(
        "<html><body><h1>Dune: Part Three (2026)</h1><p>No Extras During or After the Credits. " + ("x" * 200) + "</p></body></html>",
        "https://mediastinger.com/dune-part-three-2026-after-the-credits/",
        expected_year=2026,
    )
    merged_no = merge_post_credits([v_rp_no, ms_no], tmdb_credits=None, llm_credits=None)
    assert merged_no.status == "confirmed_no"
    assert merged_no.has_scene is False
    assert merged_no.confidence == "high"
    assert merged_no.credits_runtime_minutes == 9


def test_clean_article_extraction_survives_heavy_header_boilerplate():
    boilerplate = "<div class='nav-menu'>" + ("Menu Item Subscribe Newsletter " * 250) + "</div>"
    article_body = (
        "<article>"
        "<h1>Avengers: Doomsday Easter Eggs: 43 Marvel References</h1>"
        "<h2>Every Easter Egg Listed</h2>"
        "<p>Mobius checks his watch stuck on 12:28, a tribute to Stan Lee's birthday on December 28.</p>"
        "<p>In Doom's throne room, Kang's broken helmet sits on a pedestal as a nod to Marvel's original villain plan.</p>"
        "<p>The credits open with AC/DC's Back in Black, recalling Tony Stark's introduction in Iron Man (2008).</p>"
        "</article>"
    )
    html = f"<html><head><title>Doomsday Eggs</title><meta property='article:published_time' content='2026-12-17T12:00:00Z'></head><body>{boilerplate}{article_body}</body></html>"
    cleaned, title, pub_date = extract_clean_article(html, "https://www.gamesradar.com/avengers-doomsday-easter-eggs/")
    assert "12:28" in cleaned
    assert "Stan Lee" in cleaned
    assert "Kang" in cleaned
    assert pub_date == "2026-12-17"


def test_spam_trailer_and_pre_release_guards():
    assert usable_url("https://careers.accor.com/assets/file/dune-3-fullmovie.pdf") == ""
    assert usable_url("https://nerdist.com/article/dune-part-three-trailer-breakdown-easter-eggs/") == ""
    assert usable_url("https://www.gamesradar.com/entertainment/marvel-movies/avengers-doomsday-easter-eggs-marvel-references/") != ""

    assert is_stale_pre_release_article("2026-07-08", "2026-12-18") is True
    assert is_stale_pre_release_article("2026-12-16", "2026-12-18") is False
    assert is_stale_pre_release_article("2026-12-21", "2026-12-18") is False
    assert is_pre_release("2027-12-17", today=date(2026, 12, 22)) is True
    assert is_pre_release("2026-12-18", today=date(2026, 12, 22)) is False


def test_alias_and_remake_article_topicality():
    # Alias: "Dune 3" / "Dune Messiah" article accepted for "Dune: Part Three"
    assert article_is_about_title(
        "https://slashfilm.com/dune-3-david-lynch-rain-homage/",
        "Dune 3 includes a striking homage to David Lynch's 1984 film when rain falls on Arrakis in 2026.",
        "Dune: Part Three",
        year=2026,
        aliases=["Dune: Part Three", "Dune 3", "Dune: Messiah"],
    ) is True

    # Remake guard: article dedicated purely to 1984 Dune rejected when looking for 2021 Dune
    assert article_is_about_title(
        "https://example.com/dune-1984-easter-eggs/",
        "Dune (1984) directed by David Lynch features Kyle MacLachlan as Paul Atreides.",
        "Dune",
        year=2021,
    ) is False


def test_universal_validation_keeps_real_franchise_and_multirole_eggs():
    # Avengers: Doomsday has short 1-sentence TMDB overview without "MCU" or "Spider-Man"
    overview = "Heroes from three universes collide against an existential multiversal threat."
    cast = cast_from_tmdb([
        {"name": "Robert Downey Jr.", "character": "Victor von Doom / Doctor Doom"},
        {"name": "Robert Downey Jr.", "character": "Tony Stark"},
        {"name": "Chris Evans", "character": "Steve Rogers"},
    ])
    article = (
        "https://www.gamesradar.com/avengers-doomsday-easter-eggs/",
        "Avengers: Doomsday MCU easter eggs: Mobius checks his watch stuck on 12:28, a tribute to Stan Lee's birthday. "
        "Johnny Storm jokes with Chris Evans's Steve Rogers about whether he can turn into fire, a nod to Chris Evans "
        "playing Human Torch in the 2005 Fantastic Four movies. Robert Downey Jr. also portrays a Tony Stark variant "
        "arriving in a Stark Solutions ship. Tobey Maguire returns as Spider-Man in an Alex Ross concept art suit.",
    )
    eggs = [
        EasterEgg(
            detail="Mobius's watch is stuck at 12:28, a Stan Lee birthday tribute.",
            significance="Honors Marvel Comics creator Stan Lee (born Dec 28).",
            confidence="high",
            source_url=article[0],
            evidence_quote="Mobius checks his watch stuck on 12:28, a tribute to Stan Lee's birthday",
        ),
        EasterEgg(
            detail="Johnny Storm asks Steve Rogers if he can turn into fire, referencing Chris Evans playing Human Torch in 2005.",
            significance="",
            confidence="high",
            source_url=article[0],
            evidence_quote="a nod to Chris Evans playing Human Torch in the 2005 Fantastic Four movies",
        ),
        EasterEgg(
            detail="Robert Downey Jr. plays a Tony Stark variant arriving in a Stark Solutions ship.",
            significance="",
            confidence="high",
            source_url=article[0],
            evidence_quote="Robert Downey Jr. also portrays a Tony Stark variant arriving in a Stark Solutions ship",
        ),
        EasterEgg(
            detail="Tobey Maguire appears as Spider-Man wearing a suit based on Alex Ross concept art.",
            significance="",
            confidence="high",
            source_url=article[0],
            evidence_quote="Tobey Maguire returns as Spider-Man in an Alex Ross concept art suit",
        ),
        # Hallucinated Aquaman egg absent from source -> MUST BE DROPPED
        EasterEgg(
            detail="Aquaman swims through Latveria in an uncredited DCEU cameo.",
            significance="Sets up Justice League.",
            confidence="low",
            source_url=article[0],
            evidence_quote="Aquaman swims through Latveria",
        ),
    ]
    res = validate_eggs(
        eggs,
        title="Avengers: Doomsday",
        overview=overview,
        cast=cast,
        articles=[article],
        prefer_eggs=True,
        franchise="Avengers Collection",
    )
    assert len(res.kept) == 4
    assert len(res.dropped) == 1
    assert "ungrounded foreign franchise" in res.dropped[0][1].lower()


def test_deduplicate_eggs_promotes_corroborated_confidence():
    e1 = EasterEgg(
        detail="Mobius's watch is stuck on 12:28 as a tribute to Stan Lee's birthday.",
        confidence="medium",
        source_url="https://gamesradar.com/a",
    )
    e2 = EasterEgg(
        detail="Mobius checks his watch stuck on 12:28, a tribute to Stan Lee's December 28 birthday.",
        confidence="medium",
        source_url="https://ign.com/b",
    )
    deduped = deduplicate_eggs([e1, e2])
    assert len(deduped) == 1
    assert deduped[0].confidence == "high"


def test_searxng_search_client_preserves_both_query_budgets(monkeypatch):
    monkeypatch.setenv("SEARXNG_URL", "http://searxng.local:8080")
    monkeypatch.setenv("SEARCH_PROVIDER", "searxng")

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("q", "")
        if "post-credits" in q:
            return httpx.Response(200, json={"results": [
                {"url": "https://runpee.com/is-there-anything-extra-during-the-end-credits-of-test/", "title": "Post credit scene", "content": "Yes"},
                {"url": "https://slashfilm.com/test-post-credits/", "title": "Post credits explained", "content": "Scene"},
            ]})
        return httpx.Response(200, json={"results": [
            {"url": "https://www.gamesradar.com/test-easter-eggs/", "title": "20 Easter Eggs", "content": "Hidden details"},
            {"url": "https://spam.example/test-fullmovie.pdf", "title": "Download FullMovie 4KHD", "content": "Free"},
            {"url": "https://nerdist.com/test-trailer-breakdown/", "title": "Trailer Breakdown", "content": "Trailer"},
        ]})

    # Allow public URL check in unit test without DNS
    monkeypatch.setattr("src.sources.search_client.is_public_http_url", lambda u: u.startswith("http"))
    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: orig_client(transport=transport))

    sc = SearchClient()
    hits = asyncio.run(sc.search_movie_articles("Test Movie", 2026))
    urls = [h.url for h in hits]
    assert sc.last_provider_used == "searxng"
    assert any("runpee.com" in u for u in urls)
    assert any("gamesradar.com" in u for u in urls)
    assert not any("fullmovie.pdf" in u for u in urls)
    assert not any("trailer-breakdown" in u for u in urls)


def test_should_auto_refresh_freshness_policy():
    now = datetime(2026, 12, 22, 12, 0, 0)

    # 1. Pre-release movie stays quiet before release, refreshes once release arrives
    pre = {"release_date": "2027-05-01", "extraction_status": "pre_release", "easter_eggs": [], "pipeline_version": 2}
    assert should_auto_refresh(pre, current_pipeline_version=2, now=now) is False
    now_released = {"release_date": "2026-12-18", "extraction_status": "pre_release", "easter_eggs": [], "pipeline_version": 2}
    assert should_auto_refresh(now_released, current_pipeline_version=2, now=now) is True

    # 2. Legacy 0-egg movie analyzed by pipeline v1 auto-refreshes under v2
    legacy = {"release_date": "2026-12-18", "easter_eggs": [], "pipeline_version": 1, "reddit_scraped_at": now}
    assert should_auto_refresh(legacy, current_pipeline_version=2, now=now) is True

    # 3. Opening-week release scraped 30h ago with 0 eggs auto-refreshes; scraped 2h ago does not
    opening_stale = {
        "release_date": "2026-12-18",
        "easter_eggs": [],
        "pipeline_version": 2,
        "post_credits_status": "unknown",
        "reddit_scraped_at": now - timedelta(hours=30),
    }
    assert should_auto_refresh(opening_stale, current_pipeline_version=2, now=now) is True
    opening_fresh = dict(opening_stale, reddit_scraped_at=now - timedelta(hours=2))
    assert should_auto_refresh(opening_fresh, current_pipeline_version=2, now=now) is False

    # 4. Mature catalog movie with eggs stays cached
    classic = {
        "release_date": "1985-07-03",
        "easter_eggs": [{"detail": "Twin Pines Mall becomes Lone Pine Mall"}],
        "pipeline_version": 2,
        "post_credits_status": "confirmed_no",
        "reddit_scraped_at": now - timedelta(days=90),
    }
    assert should_auto_refresh(classic, current_pipeline_version=2, now=now) is False


def test_end_to_end_pipeline_pre_release_skips_ollama(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "http://ollama.test:11434")
    mi = MovieInsights()

    async def boom(*a, **kw):
        raise AssertionError("Ollama must not be called for pre-release movies")

    monkeypatch.setattr(mi, "extract_from_ollama", boom)
    res = asyncio.run(
        mi.scrape_movie_insights(
            "Future Epic",
            year=2028,
            release_date="2028-07-01",
            details={"title": "Future Epic", "release_date": "2028-07-01"},
        )
    )
    assert res is not None
    assert res.extraction_status == "pre_release"
    assert res.easter_eggs == []
    assert res.post_credits.status == "unknown"


def test_end_to_end_pipeline_with_mocked_sources_and_ollama(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "http://ollama.test:11434")
    mi = MovieInsights()

    wiki = WikiContext(
        page_title="Dune: Part Three",
        url="https://en.wikipedia.org/wiki/Dune:_Part_Three",
        aliases=["Dune 3", "Dune: Messiah"],
        lead="Dune: Part Three is a 2026 epic space opera film directed by Denis Villeneuve.",
        plot="Emperor Paul Atreides faces a conspiracy involving Scytale and the Bene Gesserit.",
        cast_rows=[{"name": "Anya Taylor-Joy", "character": "Alia Atreides"}],
        sections=[
            (
                "Costumes",
                "For Alia, costume designer Jacqueline West designed pieces referencing Sissy Spacek in the horror film Carrie (1976).",
            )
        ],
    )

    async def fake_wiki(*a, **kw):
        return wiki

    async def fake_spec(*a, **kw):
        return [
            SpecialistVerdict(
                source_name="runpee",
                url="https://runpee.com/is-there-anything-extra-during-the-end-credits-of-dune-part-three/",
                has_any=False,
                has_during_credits=False,
                has_after_credits=False,
                credits_runtime_minutes=9,
                spoiler_free_hint="There is nothing extra during or after the end credits.",
                worth_staying=False,
                raw_excerpt="Anything Extra? No. Credits run 9 minutes.",
            )
        ]

    async def fake_search(*a, **kw):
        return [SearchHit(url="https://slashfilm.com/dune-part-three-rain-lynch/", title="Dune 3 Lynch Homage")]

    async def fake_fetch(*a, **kw):
        return (
            [
                FetchedArticle(
                    url="https://slashfilm.com/dune-part-three-rain-lynch/",
                    title="Dune: Part Three Rain Homage",
                    published_date="2026-12-20",
                    text="Dune 3 pays direct homage to David Lynch's 1984 Dune ending when rain falls on Arrakis in the 2026 sequel.",
                )
            ],
            {"ok": 1, "blocked": 0, "short": 0, "pre_release_skipped": 0, "error": 0},
        )

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        # Verify native JSON Schema format, num_ctx, num_predict, and think=False!
        assert isinstance(payload["format"], dict)
        assert payload["options"]["num_ctx"] >= 16384
        assert payload["options"]["num_predict"] >= 2000
        assert payload.get("think") is False
        # [S1]=runpee, [S2]=slashfilm, [S3]=wikipedia
        out = {
            "post_credits": {
                "status": "confirmed_no",
                "has_mid_credits": False,
                "has_post_credits": False,
                "scene_count": 0,
                "spoiler_free_hint": "No extra scenes during or after the 9-minute credits.",
                "worth_staying": False,
                "credits_runtime_minutes": 9,
                "confidence": "high",
                "source_ids": [1],
            },
            "easter_eggs": [
                {
                    "title": "David Lynch 1984 Homage",
                    "detail": "Rain falling on Arrakis pays direct homage to David Lynch's 1984 Dune ending.",
                    "significance": "Connects Villeneuve's finale back to the 1984 adaptation.",
                    "category": "homage",
                    "confidence": "high",
                    "source_id": 2,
                    "evidence_quote": "direct homage to David Lynch's 1984 Dune ending when rain falls on Arrakis",
                },
                {
                    "title": "Carrie Costume Reference",
                    "detail": "Alia's blood-smeared costume references Sissy Spacek in the 1976 horror film Carrie.",
                    "significance": "",
                    "category": "prop_or_costume",
                    "confidence": "high",
                    "source_id": 3,
                    "evidence_quote": "costume designer Jacqueline West designed pieces referencing Sissy Spacek in the horror film Carrie",
                },
            ],
        }
        return httpx.Response(
            200,
            json={"done_reason": "stop", "message": {"content": json.dumps(out)}},
        )

    monkeypatch.setattr(mi.wiki, "fetch_movie_context", fake_wiki)
    monkeypatch.setattr(mi.specialists, "fetch_verdicts", fake_spec)
    monkeypatch.setattr(mi.search, "search_movie_articles", fake_search)
    monkeypatch.setattr(mi.search, "search_fallback_articles", lambda *a, **kw: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(mi.fetcher, "fetch_hits", fake_fetch)

    transport = httpx.MockTransport(ollama_handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: orig_client(transport=transport))

    details = {
        "id": 202603,
        "title": "Dune: Part Three",
        "release_date": "2026-12-18",
        "overview": "Paul Atreides faces the fallout of his rule.",
        "credits": {"cast": [{"name": "Timothee Chalamet", "character": "Paul Atreides"}], "crew": []},
        "keywords": {"keywords": []},
    }
    res = asyncio.run(mi.scrape_movie_insights("Dune: Part Three", year=2026, details=details))
    assert res is not None
    assert res.extraction_status == "complete"
    assert res.post_credits.status == "confirmed_no"
    assert res.post_credits.has_scene is False
    assert res.post_credits.confidence == "high"
    assert res.post_credits.credits_runtime_minutes == 9
    assert len(res.easter_eggs) == 2
    assert res.easter_eggs[0].source_url == "https://slashfilm.com/dune-part-three-rain-lynch/"
    assert res.easter_eggs[1].source_url == "https://en.wikipedia.org/wiki/Dune:_Part_Three"


# ---------------------------------------------------------------------------
# AgentFlow PR #13 review regression tests
# ---------------------------------------------------------------------------


def test_specialist_url_matching_uses_exact_hostname():
    from src.sources.post_credits_specialists import (
        parse_specialist_url,
        specialist_source_for_url,
    )

    assert specialist_source_for_url("https://runpee.com/some-movie/") == "runpee"
    assert specialist_source_for_url("https://www.runpee.com/some-movie/") == "runpee"
    assert specialist_source_for_url("https://aftercredits.com/2026/12/movie/") == "aftercredits"
    assert specialist_source_for_url("https://mediastinger.com/movie-2026/") == "mediastinger"

    # Untrusted hosts containing specialist domain names in path/query/prefix MUST be rejected
    spoof_urls = [
        "https://evil.example/runpee.com-movie/",
        "https://evil.example/?ref=aftercredits.com",
        "https://notrunpee.com/movie/",
        "https://evilmediastinger.com/movie/",
    ]
    spoof_html = "<html><body><h1>Movie (2026)</h1><p>Anything Extra? Yes, there is a scene after the credits.</p></body></html>"
    for bad in spoof_urls:
        assert specialist_source_for_url(bad) is None
        assert parse_specialist_url(bad, spoof_html, expected_year=2026) is None


def test_international_film_preserves_primary_year_and_worldwide_release():
    from src.tmdb_client import TMDBClient, extract_earliest_release_date

    # Film released in France in 2025, scheduled for US theatrical release in 2027
    details = {
        "id": 999001,
        "title": "Anatomy of a Sequel",
        "original_title": "Anatomie d'une suite",
        "release_date": "2025-11-12",
        "release_dates": {
            "results": [
                {"iso_3166_1": "FR", "release_dates": [{"type": 3, "release_date": "2025-11-12T00:00:00.000Z"}]},
                {"iso_3166_1": "US", "release_dates": [{"type": 3, "release_date": "2027-02-19T00:00:00.000Z"}]},
            ]
        },
        "credits": {"cast": [], "crew": []},
        "keywords": {"keywords": []},
    }
    client = TMDBClient()
    formatted = client.format_movie(details, tier="recent")
    # Primary identity year & release_date must NOT shift to the later 2027 US release
    assert formatted["release_date"] == "2025-11-12"
    assert formatted["year"] == 2025
    assert extract_earliest_release_date(details) == "2025-11-12"
    assert is_pre_release(extract_earliest_release_date(details)) is False


def test_festival_premiere_excluded_and_release_window_uses_us_or_primary(monkeypatch):
    from datetime import date, timedelta
    from src.tmdb_client import extract_earliest_release_date

    # Case 1: Film only had a festival premiere (type 1) in the past; commercial release is still in the future.
    past_festival = (date.today() - timedelta(days=90)).isoformat()
    future_wide = (date.today() + timedelta(days=60)).isoformat()
    festival_only_details = {
        "id": 999002,
        "title": "Festival Hit",
        "release_date": future_wide,
        "release_dates": {
            "results": [
                {"iso_3166_1": "FR", "release_dates": [{"type": 1, "release_date": f"{past_festival}T00:00:00.000Z"}]},
                {"iso_3166_1": "US", "release_dates": [{"type": 3, "release_date": f"{future_wide}T00:00:00.000Z"}]},
            ]
        },
        "credits": {"cast": [], "crew": []},
        "keywords": {"keywords": []},
    }
    assert extract_earliest_release_date(festival_only_details) == future_wide
    assert is_pre_release(extract_earliest_release_date(festival_only_details)) is True

    # Case 2: Film premiered at a festival in May, wide theatrical release in US in Dec.
    # Specialists (AfterCredits /YYYY/MM/) and stale-article filter must receive the US theatrical date, not May premiere.
    mi = MovieInsights()
    seen_spec_dates = []
    seen_fetch_dates = []

    async def fake_wiki(*a, **kw):
        return None

    async def fake_spec(*a, **kw):
        seen_spec_dates.append(kw.get("release_date"))
        return []

    async def fake_search(*a, **kw):
        return [SearchHit(url="https://slashfilm.com/festival-hit-eggs/", title="Easter Eggs")]

    async def fake_fetch(*a, **kw):
        seen_fetch_dates.append(kw.get("release_date"))
        return ([], {"ok": 0, "blocked": 0, "short": 0, "pre_release_skipped": 0, "error": 0})

    monkeypatch.setattr(mi.wiki, "fetch_movie_context", fake_wiki)
    monkeypatch.setattr(mi.specialists, "fetch_verdicts", fake_spec)
    monkeypatch.setattr(mi.search, "search_movie_articles", fake_search)
    monkeypatch.setattr(mi.search, "search_fallback_articles", lambda *a, **kw: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(mi.fetcher, "fetch_hits", fake_fetch)

    released_details = {
        "id": 999003,
        "title": "Festival Hit",
        "release_date": "2026-09-01",
        "release_dates": {
            "results": [
                {"iso_3166_1": "FR", "release_dates": [{"type": 1, "release_date": "2026-05-14T00:00:00.000Z"}]},
                {"iso_3166_1": "FR", "release_dates": [{"type": 3, "release_date": "2026-09-01T00:00:00.000Z"}]},
                {"iso_3166_1": "US", "release_dates": [{"type": 3, "release_date": "2026-12-18T00:00:00.000Z"}]},
            ]
        },
        "credits": {"cast": [], "crew": []},
        "keywords": {"keywords": []},
    }
    asyncio.run(mi.scrape_movie_insights("Festival Hit", year=2026, details=released_details))
    assert seen_spec_dates == ["2026-12-18"]
    assert seen_fetch_dates == ["2026-12-18"]


def test_ollama_timeout_does_not_trigger_trimmed_prompt_retry(monkeypatch):
    from src.context_builder import ContextPacket
    from src.movie_insights import OllamaExtractError

    monkeypatch.setenv("OLLAMA_HOST", "http://ollama.test:11434")
    mi = MovieInsights()

    calls = []

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        raise httpx.ReadTimeout("read timed out")

    transport = httpx.MockTransport(timeout_handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: orig_client(transport=transport))

    big_packet = ContextPacket(
        prompt_context="A" * 20000,
        source_map={1: "https://example.com/a"},
        source_texts={1: "A" * 20000},
        articles_for_validation=[("https://example.com/a", "A" * 20000)],
    )
    with pytest.raises(OllamaExtractError) as exc_info:
        asyncio.run(mi.extract_from_ollama("Big Movie", 2026, big_packet))
    assert exc_info.value.retryable_with_trim is False
    assert len(calls) == 1  # Must NOT issue a second 420s trimmed retry on timeout!

    # Now verify JSON parse error on a >16K prompt DOES trigger one trimmed retry
    parse_calls = []

    def bad_json_then_ok(request: httpx.Request) -> httpx.Response:
        parse_calls.append(len(request.content))
        if len(parse_calls) == 1:
            return httpx.Response(200, json={"done_reason": "length", "message": {"content": "{broken"}})
        ok = {"post_credits": {"status": "unknown", "has_mid_credits": False, "has_post_credits": False, "scene_count": 0, "confidence": "low"}, "easter_eggs": []}
        return httpx.Response(200, json={"done_reason": "stop", "message": {"content": json.dumps(ok)}})

    transport2 = httpx.MockTransport(bad_json_then_ok)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: orig_client(transport=transport2))
    _pc, _eggs, reason = asyncio.run(mi.extract_from_ollama("Big Movie", 2026, big_packet))
    assert reason == "stop"
    assert len(parse_calls) == 2
    assert parse_calls[1] < parse_calls[0]


def test_searxng_manifest_pins_image_and_uses_secret_ref():
    manifest = open("kubernetes/searxng.yaml", encoding="utf-8").read()
    assert "searxng/searxng:latest" not in manifest
    assert "CHANGE_ME_SEARXNG_SECRET" not in manifest
    assert "secretKeyRef:" in manifest
    assert "name: searxng-secret" in manifest


def test_postgres_status_backfill_pre_release_preservation_and_failed_cooldown():
    import os

    dsn = os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql://moviesync:test-only-db@127.0.0.1:5432/moviesync",
    )
    if "127.0.0.1" not in dsn and "localhost" not in dsn:
        pytest.skip("refusing non-local database")
    asyncpg = pytest.importorskip("asyncpg")

    from src import config
    from src.database import DatabaseManager
    from src.models import EasterEgg, EnhancedMovie, MovieInsightsData, PostCreditsScene
    from tests.test_schema_startup import _reset

    async def run():
        try:
            conn = await asyncpg.connect(dsn)
        except Exception:
            pytest.skip("local test postgres not reachable")
            return
        try:
            await _reset(conn)
            # Seed legacy rows BEFORE running schema migration:
            # id=10 has has_scene=TRUE, id=11 has has_scene=FALSE
            await conn.execute(
                "INSERT INTO movies (id, title, year) VALUES (10, 'Legacy Yes', 2024), (11, 'Legacy No', 2024)"
            )
            await conn.execute(
                "INSERT INTO post_credits (movie_id, has_scene, scene_count) VALUES (10, TRUE, 1), (11, FALSE, 0)"
            )
        finally:
            await conn.close()

        config.settings.database_url = dsn
        db = DatabaseManager()
        await db.connect()
        try:
            # 1) Legacy has_scene=TRUE backfilled to 'confirmed_yes'; has_scene=FALSE stays NULL (not 'unknown')
            row10 = await db.get_movie_by_id(10)
            row11 = await db.get_movie_by_id(11)
            assert row10["post_credits_status"] == "confirmed_yes"
            assert row11["post_credits_status"] is None

            # 2) Pre-release upsert must NOT wipe existing easter eggs or confirmed post_credits
            seeded = EnhancedMovie(
                id=20,
                title="World Premiere Film",
                year=2025,
                release_date="2025-11-12",
                tier="on-demand",
                movie_insights=MovieInsightsData(
                    easter_eggs=[EasterEgg(detail="Existing egg", significance="Sig", confidence="high")],
                    post_credits=PostCreditsScene(has_scene=True, scene_count=1, status="confirmed_yes"),
                    extraction_status="complete",
                ),
            )
            await db.upsert_movie(seeded)
            pre_rel = EnhancedMovie(
                id=20,
                title="World Premiere Film",
                year=2025,
                release_date="2025-11-12",
                tier="on-demand",
                movie_insights=MovieInsightsData(
                    easter_eggs=[],
                    post_credits=PostCreditsScene(has_scene=False, scene_count=0, status="unknown"),
                    extraction_status="pre_release",
                ),
            )
            await db.upsert_movie(pre_rel)
            preserved = await db.get_movie_by_id(20)
            assert preserved["has_scene"] is True
            assert preserved["post_credits_status"] == "confirmed_yes"
            assert len(json.loads(preserved["easter_eggs"])) == 1

            # 3) Failed job cooldown & attempt preservation
            await db.pool.execute(
                """
                INSERT INTO extract_jobs (movie_id, title, year, status, attempts, finished_at)
                VALUES (30, 'Failing Movie', 2026, 'failed', 3, NOW())
                """
            )
            # Immediate regular search enqueue must NOT requeue within 30-minute cooldown
            await db.enqueue_extract(30, "Failing Movie", 2026, refresh=False)
            st = await db.pool.fetchrow("SELECT status, attempts FROM extract_jobs WHERE movie_id = 30")
            assert st["status"] == "failed"
            assert st["attempts"] == 3

            # After 30-minute cooldown, regular enqueue requeues WITHOUT resetting attempts to 0
            await db.pool.execute(
                "UPDATE extract_jobs SET finished_at = NOW() - INTERVAL '31 minutes' WHERE movie_id = 30"
            )
            await db.enqueue_extract(30, "Failing Movie", 2026, refresh=False)
            st2 = await db.pool.fetchrow("SELECT status, attempts FROM extract_jobs WHERE movie_id = 30")
            assert st2["status"] == "queued"
            assert st2["attempts"] == 3

            # Explicit refresh=True DOES requeue immediately AND resets attempts to 0
            await db.pool.execute(
                "UPDATE extract_jobs SET status = 'failed', attempts = 3, finished_at = NOW() WHERE movie_id = 30"
            )
            await db.enqueue_extract(30, "Failing Movie", 2026, refresh=True)
            st3 = await db.pool.fetchrow("SELECT status, attempts FROM extract_jobs WHERE movie_id = 30")
            assert st3["status"] == "queued"
            assert st3["attempts"] == 0
        finally:
            await db.close()

    asyncio.run(run())

