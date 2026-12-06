import logging
from dotenv import load_dotenv

load_dotenv()

from config import DEFAULT_BATCH_SIZE
from db import (
    compute_taste_fingerprint,
    init_db,
    list_recommendation_feedback,
    list_titles,
    load_cached_taste_summary,
    load_settings,
    save_cached_taste_summary,
    upsert_title,
)
from mailer import send_digest_email
from models import (
    EnrichedRecommendation,
    MediaType,
    RecommendationFeedback,
    TasteSettings,
    TitleRecord,
)
from recommender import generate_recommendations
from tmdb import enrich_recommendations_parallel

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("weekly_digest")


def run_digest(
    count: int = DEFAULT_BATCH_SIZE,
    recipient_email: str = "ehudmi12@gmail.com",
) -> None:
    logger.info("Initializing database and loading taste settings...")
    init_db()
    history: list[TitleRecord] = list_titles()
    feedback_list: list[RecommendationFeedback] = list_recommendation_feedback()
    settings: TasteSettings = load_settings()

    suppressed_keys: set[tuple[MediaType, str]] = {
        (fb.media_type, fb.title.strip().lower())
        for fb in feedback_list
        if fb.permanently_excluded or fb.reject_count >= 3
    }

    current_fp = compute_taste_fingerprint(history, settings)
    saved_summary, saved_fp = load_cached_taste_summary()
    use_cached = bool(saved_summary.strip()) and current_fp == saved_fp

    logger.info(
        "Generating %d recommendations from %d library entries (region=%s, wildcard=%d%%, cached_taste=%s)...",
        count,
        len(history),
        settings.region,
        settings.surprise_pct,
        use_cached,
    )
    plan = generate_recommendations(
        history=history,
        settings=settings,
        count=int(count),
        feedback_entries=feedback_list,
        cached_taste_summary=saved_summary if use_cached else "",
        refresh_taste_summary=not use_cached,
    )
    save_cached_taste_summary(plan.taste_summary, current_fp)

    raw_candidates: list[tuple[str, MediaType, int | None, bool, str]] = [
        (
            rec.title,
            rec.media_type,
            rec.release_year,
            rec.is_wildcard,
            rec.match_reason,
        )
        for rec in plan.recommendations
        if (rec.media_type, rec.title.strip().lower()) not in suppressed_keys
    ]

    enriched: list[EnrichedRecommendation] = enrich_recommendations_parallel(
        raw_items=raw_candidates,
        settings=settings,
        max_workers=4,
    )
    filtered_enriched = [
        item
        for item in enriched
        if (item.media_type, item.title.strip().lower()) not in suppressed_keys
    ]

    for candidate in filtered_enriched:
        upsert_title(
            TitleRecord(
                title=candidate.title,
                media_type=candidate.media_type,
                release_year=candidate.year,
                tmdb_rating=candidate.rating,
                status="recommended",
                is_wildcard=candidate.is_wildcard,
                reason=candidate.match_reason,
                tmdb_id=candidate.tmdb_id,
            )
        )

    logger.info(
        "Enriched %d/%d recommendations.",
        len(filtered_enriched),
        len(plan.recommendations),
    )
    if filtered_enriched:
        send_digest_email(
            subject="Your Personal Movie & TV Recommendations",
            taste_summary=plan.taste_summary,
            items=filtered_enriched,
            region=settings.region,
            recipient_email=recipient_email,
        )
        logger.info("Digest email sent to %s.", recipient_email)
    else:
        logger.warning("No enriched recommendations available; skipping email.")


if __name__ == "__main__":
    run_digest()
