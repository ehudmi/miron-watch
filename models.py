from dataclasses import dataclass, field
from typing import Literal

MediaType = Literal["movie", "tv"]
TitleStatus = Literal["liked", "watched", "disliked", "recommended"]
FeedbackAction = Literal["not_for_me", "ask_later", "accepted"]

RATING_MIN: float = 1.0
RATING_MAX: float = 10.0
RATING_STEP: float = 0.5


def normalize_rating(raw_rating: float | None) -> float | None:
    """Clamps a numeric score to [1.0, 10.0] and snaps to 0.5 increments."""
    if raw_rating is None:
        return None
    clamped = max(RATING_MIN, min(RATING_MAX, float(raw_rating)))
    return round(clamped * 2.0) / 2.0


def rating_to_status(
    rating: float | None,
    default_unrated: TitleStatus = "watched",
) -> TitleStatus:
    """Maps an optional 1.0–10.0 score to a TitleStatus without inventing scores."""
    norm = normalize_rating(rating)
    if norm is None:
        return default_unrated
    if norm >= 7.5:
        return "liked"
    if norm <= 4.0:
        return "disliked"
    return "watched"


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
class RecommendationFeedback:
    title: str
    media_type: MediaType
    release_year: int | None = None
    tmdb_id: int | None = None
    action: FeedbackAction = "ask_later"
    reject_count: int = 1
    permanently_excluded: bool = False
    updated_at: str = ""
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
