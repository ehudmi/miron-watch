from dataclasses import dataclass, field
from typing import Literal

MediaType = Literal["movie", "tv"]
TitleStatus = Literal["liked", "watched", "disliked", "recommended"]


@dataclass
class TasteSettings:
    surprise_pct: int = 25
    region: str = "IL"
    excluded_countries: list[str] = field(default_factory=lambda: ["IN"])
    excluded_languages: list[str] = field(default_factory=lambda: ["hi", "ta", "te"])
    excluded_notes: str = "No Indian/Bollywood movies, no slapstick, no reality TV."


@dataclass
class TitleRecord:
    title: str
    media_type: MediaType
    release_year: int | None = None
    rating: float | None = None
    tmdb_rating: float | None = None
    notes: str = ""
    review_text: str = ""
    status: TitleStatus = "watched"
    is_wildcard: bool = False
    reason: str = ""
    imdb_id: str | None = None
    tmdb_id: int | None = None
    id: int | None = None


@dataclass
class TmdbCandidate:
    tmdb_id: int
    media_type: MediaType
    title: str
    year: int | None
    rating: float | None
    overview: str = ""
    poster_url: str | None = None


@dataclass
class EnrichedRecommendation:
    tmdb_id: int
    media_type: MediaType
    title: str
    year: int | None
    overview: str
    rating: float
    genres: list[str]
    poster_url: str | None
    streaming: list[str]
    match_reason: str
    is_wildcard: bool
