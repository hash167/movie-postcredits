from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


class EasterEgg(BaseModel):
    detail: str
    significance: str = ""
    confidence: str = "medium"
    source_url: Optional[str] = None
    title: Optional[str] = None
    category: Optional[str] = None
    evidence_quote: Optional[str] = None


class PostCreditsScene(BaseModel):
    has_scene: bool
    scene_count: int = 0
    descriptions: List[str] = Field(default_factory=list)
    worth_staying: Optional[bool] = None
    spoiler_free_hint: Optional[str] = None
    status: str = "unknown"  # confirmed_yes | confirmed_no | unknown
    mid_credits: Optional[str] = None
    post_credits: Optional[str] = None
    credits_runtime_minutes: Optional[int] = None
    format_caveat: Optional[str] = None
    confidence: str = "medium"
    sources: List[str] = Field(default_factory=list)


class MovieInsightsData(BaseModel):
    easter_eggs: List[EasterEgg] = Field(default_factory=list)
    post_credits: PostCreditsScene
    discussion_count: int = 0
    community_rating: Optional[float] = None
    source_urls: List[str] = Field(default_factory=list)
    extraction_status: str = "complete"  # pre_release | complete | partial | no_sources
    article_count: int = 0
    pipeline_version: int = 2
    diagnostics: Dict[str, Any] = Field(default_factory=dict)


class EnhancedMovie(BaseModel):
    id: int
    title: str
    year: int
    release_date: Optional[str] = None
    runtime_minutes: int = 0
    poster_path: Optional[str] = None
    overview: str = ""
    vote_average: float = 0.0
    popularity: float = 0.0
    tier: str
    imdb_id: Optional[str] = None
    original_title: Optional[str] = None
    wikidata_id: Optional[str] = None
    aliases: List[str] = Field(default_factory=list)
    franchise: Optional[str] = None
    director: Optional[str] = None
    movie_insights: Optional[MovieInsightsData] = None
    last_updated: datetime = Field(default_factory=datetime.now)


# --- Strict JSON Schema models for Ollama constrained decoding ---

EggCategory = Literal[
    "cameo",
    "callback",
    "comic_or_book_nod",
    "visual_detail",
    "prop_or_costume",
    "soundtrack",
    "homage",
    "sequel_setup",
    "trivia",
]


class ExtractedPostCredits(BaseModel):
    status: Literal["confirmed_yes", "confirmed_no", "unknown"] = "unknown"
    has_mid_credits: bool = False
    has_post_credits: bool = False
    scene_count: int = Field(default=0, ge=0, le=10)
    mid_credits_summary: Optional[str] = None
    post_credits_summary: Optional[str] = None
    spoiler_free_hint: Optional[str] = None
    worth_staying: Optional[bool] = None
    credits_runtime_minutes: Optional[int] = None
    format_caveat: Optional[str] = None
    confidence: Literal["high", "medium", "low"] = "low"
    source_ids: List[int] = Field(default_factory=list)


class ExtractedEasterEgg(BaseModel):
    title: str = Field(default="", max_length=120)
    detail: str
    significance: str = ""
    category: EggCategory = "trivia"
    confidence: Literal["high", "medium", "low"] = "medium"
    source_id: int
    evidence_quote: str = ""


class MovieExtractionOutput(BaseModel):
    post_credits: ExtractedPostCredits
    easter_eggs: List[ExtractedEasterEgg] = Field(default_factory=list)
