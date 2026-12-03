import logging
from dotenv import load_dotenv

load_dotenv()

from config import DEFAULT_BATCH_SIZE
from db import init_db, list_titles, load_settings, upsert_title
from mailer import send_digest_email
from models import EnrichedRecommendation, TasteSettings, TitleRecord
from recommender import generate_recommendations
from tmdb import search_and_enrich

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("weekly_digest")


def run_digest(count: int = DEFAULT_BATCH_SIZE) -> None:
    logger.info("Initializing database and loading taste settings...")
    init_db()
    history: list[TitleRecord] = list_titles()
    settings: TasteSettings = load_settings()

    logger.info(
        "Generating %d recommendations from %d library entries (region=%s, wildcard=%d%%)...",
        count,
        len(history),
        settings.region,
        settings.surprise_pct,
    )
    plan = generate_recommendations(
        history=history,
        settings=settings,
        count=int(count),
    )

    enriched: list[EnrichedRecommendation] = []
    for rec in plan.recommendations:
        candidate = search_and_enrich(
            title=rec.title,
            media_type=rec.media_type,
            match_reason=rec.match_reason,
            is_wildcard=rec.is_wildcard,
            settings=settings,
            year=rec.release_year,
        )
        if candidate is not None:
            enriched.append(candidate)
            upsert_title(
                TitleRecord(
                    title=candidate.title,
                    media_type=candidate.media_type,
                    release_year=candidate.year,
                    status="recommended",
                    is_wildcard=candidate.is_wildcard,
                    reason=candidate.match_reason,
                    tmdb_id=candidate.tmdb_id,
                )
            )

    logger.info(
        "Enriched %d/%d recommendations.", len(enriched), len(plan.recommendations)
    )
    if enriched:
        send_digest_email(
            subject="Your Personal Movie & TV Recommendations",
            taste_summary=plan.taste_summary,
            items=enriched,
            region=settings.region,
        )
        logger.info("Digest email sent.")
    else:
        logger.warning("No enriched recommendations available; skipping email.")


if __name__ == "__main__":
    run_digest()
