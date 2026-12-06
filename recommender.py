import os
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field
from models import MediaType, RecommendationFeedback, TasteSettings, TitleRecord

PRIMARY_MODEL = (
    os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
)
FALLBACK_MODEL = "gemini-3.5-flash-lite"


class RecommendationItem(BaseModel):
    title: str = Field(description="Exact title of the movie or TV series")
    media_type: MediaType
    release_year: int = Field(description="Four-digit release or premiere year")
    is_wildcard: bool = Field(
        description="True if this is a controlled surprise/exploration pick outside standard taste assumptions"
    )
    match_reason: str = Field(
        description="Concise explanation tied to taste profile, written reviews, or why this wildcard experiments well"
    )


class TasteRecommendationResponse(BaseModel):
    taste_summary: str = Field(
        description="2-3 sentence synthesis of tastes, review themes, and dislikes"
    )
    recommendations: list[RecommendationItem]


def _call_gemini_structured(
    client: genai.Client,
    model_name: str,
    prompt: str,
) -> TasteRecommendationResponse:
    response = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=TasteRecommendationResponse,
            temperature=0.65,
        ),
    )

    if not response.text:
        raise ValueError(
            f"Gemini model '{model_name}' returned an empty response body."
        )

    return TasteRecommendationResponse.model_validate_json(response.text)


def generate_recommendations(
    history: list[TitleRecord],
    settings: TasteSettings,
    mood_prompt: str = "",
    count: int = 6,
    model_name: str = PRIMARY_MODEL,
    feedback_entries: list[RecommendationFeedback] | None = None,
    cached_taste_summary: str = "",
    refresh_taste_summary: bool = False,
) -> TasteRecommendationResponse:
    client = genai.Client()  # Reads GEMINI_API_KEY from environment

    wildcard_count = round(count * (settings.surprise_pct / 100.0))
    core_count = max(0, count - wildcard_count)

    known_lines: list[str] = []
    excluded_titles: list[str] = []

    for item in history:
        excluded_titles.append(f"{item.title} ({item.media_type})")
        review_snippet = (
            f' | review: "{item.review_text[:220]}"' if item.review_text else ""
        )
        note_snippet = f' | note: "{item.notes}"' if item.notes else ""
        rating_str = f"{item.rating:.1f}/10" if item.rating is not None else "unrated"
        known_lines.append(
            f"- {item.title} [{item.media_type}, {item.release_year or 'n/a'}]: "
            f"status={item.status}, rating={rating_str}{note_snippet}{review_snippet}"
        )

    permanent_blocks: list[str] = []
    deferred_titles: list[str] = []
    for fb in feedback_entries or []:
        label = f"{fb.title} ({fb.media_type})"
        if fb.permanently_excluded or fb.reject_count >= 3:
            permanent_blocks.append(label)
        elif fb.action == "ask_later":
            deferred_titles.append(label)

    all_blocked = list(dict.fromkeys(excluded_titles + permanent_blocks))
    countries_str = (
        ", ".join(settings.excluded_countries)
        if settings.excluded_countries
        else "None"
    )
    langs_str = (
        ", ".join(settings.excluded_languages)
        if settings.excluded_languages
        else "None"
    )

    if cached_taste_summary.strip() and not refresh_taste_summary:
        taste_instruction = (
            "Baseline taste profile (preserve core taste identity unless recent history or session mood warrants nuance):\n"
            f'"{cached_taste_summary.strip()}"'
        )
    else:
        taste_instruction = (
            "Synthesize a fresh 2-3 sentence taste_summary from the user's viewing history, ratings, "
            "notes, and written reviews."
        )

    prompt = f"""
Analyze the user's viewing history, ratings, notes, and written reviews, then recommend {count} distinct movies or TV series.
Note that `rating` (1.0-10.0 scale in 0.5 increments, or unrated) is separate from `status` (liked, watched, disliked, recommended).

{taste_instruction}

Split the batch into:
- {core_count} core matches (is_wildcard=false): closely aligned with established taste and high ratings.
- {wildcard_count} wildcard/surprise picks (is_wildcard=true): experiment with unfamiliar eras, styles, or adjacent genres while respecting all hard exclusions.

Hard exclusions (NEVER violate):
- Excluded country codes: {countries_str}
- Excluded original language codes: {langs_str}
- Additional rules: {settings.excluded_notes or "None"}

Do NOT recommend anything already in history or permanently rejected (3+ rejections):
{", ".join(all_blocked) if all_blocked else "None"}

Avoid repeating these deferred ("ask me another time") titles in this batch unless no better match exists:
{", ".join(deferred_titles) if deferred_titles else "None"}

User history & reviews:
{chr(10).join(known_lines) if known_lines else "- No prior entries yet."}

Session mood / filter:
{mood_prompt or "Balanced across best matches and configured wildcard ratio."}
""".strip()

    try:
        return _call_gemini_structured(client, model_name, prompt)
    except errors.APIError:
        if model_name != FALLBACK_MODEL:
            return _call_gemini_structured(client, FALLBACK_MODEL, prompt)
        raise
