import os
from typing import cast
import requests
from models import EnrichedRecommendation, MediaType, TasteSettings, TitleRecord
from collections.abc import Callable
from dataclasses import dataclass, field

TMDB_BASE_URL = "https://api.themoviedb.org/3"
TMDB_IMG_BASE = "https://image.tmdb.org/t/p/w500"


@dataclass
class BackfillReport:
    updated_records: list[TitleRecord] = field(default_factory=list)
    scanned: int = 0
    skipped_complete: int = 0
    tmdb_found: int = 0
    imdb_found: int = 0
    errors: list[str] = field(default_factory=list)


def _tmdb_headers() -> dict[str, str]:
    token = os.environ.get("TMDB_BEARER_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing TMDB_BEARER_TOKEN in environment.")
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }


def _extract_year(item: dict[str, object], media_type: MediaType) -> int | None:
    date_key = "first_air_date" if media_type == "tv" else "release_date"
    raw_date = str(item.get(date_key) or "").strip()
    if len(raw_date) >= 4 and raw_date[:4].isdigit():
        return int(raw_date[:4])
    return None


def _fetch_watch_providers(
    tmdb_id: int, media_type: MediaType, region: str
) -> list[str]:
    endpoint = "tv" if media_type == "tv" else "movie"
    url = f"{TMDB_BASE_URL}/{endpoint}/{tmdb_id}/watch/providers"
    resp = requests.get(url, headers=_tmdb_headers(), timeout=15)
    if resp.status_code != 200:
        return []

    payload: object = resp.json()
    if not isinstance(payload, dict):
        return []
    results_obj = payload.get("results")
    if not isinstance(results_obj, dict):
        return []
    region_obj = results_obj.get(region.upper())
    if not isinstance(region_obj, dict):
        return []
    flatrate_obj = region_obj.get("flatrate")
    if not isinstance(flatrate_obj, list):
        return []

    providers: list[str] = []
    for entry in flatrate_obj:
        if isinstance(entry, dict) and entry.get("provider_name"):
            name = str(entry["provider_name"]).strip()
            if name and name not in providers:
                providers.append(name)
    return providers


def fetch_imdb_id_from_tmdb(tmdb_id: int, media_type: MediaType) -> str | None:
    endpoint = "tv" if media_type == "tv" else "movie"
    url = f"{TMDB_BASE_URL}/{endpoint}/{tmdb_id}/external_ids"
    resp = requests.get(url, headers=_tmdb_headers(), timeout=15)
    if resp.status_code != 200:
        return None
    data: object = resp.json()
    if not isinstance(data, dict):
        return None
    imdb_val = data.get("imdb_id")
    if isinstance(imdb_val, str) and imdb_val.strip().startswith("tt"):
        return imdb_val.strip()
    return None


def search_and_enrich(
    title: str,
    media_type: MediaType,
    match_reason: str,
    is_wildcard: bool,
    settings: TasteSettings,
    year: int | None = None,
) -> EnrichedRecommendation | None:
    endpoint = "tv" if media_type == "tv" else "movie"
    params: dict[str, str | int] = {
        "query": title,
        "include_adult": "false",
    }
    if year is not None:
        year_param = (
            "first_air_date_year" if media_type == "tv" else "primary_release_year"
        )
        params[year_param] = year

    resp = requests.get(
        f"{TMDB_BASE_URL}/search/{endpoint}",
        headers=_tmdb_headers(),
        params=params,
        timeout=15,
    )
    if resp.status_code != 200:
        return None

    payload: object = resp.json()
    if not isinstance(payload, dict):
        return None
    results_obj = payload.get("results")
    if not isinstance(results_obj, list) or not results_obj:
        return None

    first_match = results_obj[0]
    if not isinstance(first_match, dict):
        return None

    raw_id = first_match.get("id")
    if not isinstance(raw_id, (int, float)):
        return None
    tmdb_id = int(raw_id)

    # Guardrail check on original language if configured
    orig_lang = str(first_match.get("original_language") or "").strip().lower()
    if orig_lang and orig_lang in {
        lang.lower() for lang in settings.excluded_languages
    }:
        return None

    # Fetch full details for genres & origin countries
    detail_resp = requests.get(
        f"{TMDB_BASE_URL}/{endpoint}/{tmdb_id}",
        headers=_tmdb_headers(),
        timeout=15,
    )
    details: dict[str, object] = {}
    if detail_resp.status_code == 200:
        detail_json: object = detail_resp.json()
        if isinstance(detail_json, dict):
            details = cast(dict[str, object], detail_json)

    # Guardrail check on origin country if configured
    excluded_countries = {c.upper() for c in settings.excluded_countries}
    if excluded_countries:
        origin_countries_raw = details.get("origin_country")
        if isinstance(origin_countries_raw, list):
            if any(str(c).upper() in excluded_countries for c in origin_countries_raw):
                return None

    raw_genres = details.get("genres")
    genres: list[str] = (
        [
            str(g["name"]).strip()
            for g in raw_genres
            if isinstance(g, dict) and g.get("name")
        ]
        if isinstance(raw_genres, list)
        else []
    )

    resolved_title = str(
        first_match.get("name" if media_type == "tv" else "title")
        or details.get("name" if media_type == "tv" else "title")
        or title
    ).strip()
    resolved_year = _extract_year(first_match, media_type) or year
    overview = str(first_match.get("overview") or details.get("overview") or "").strip()

    raw_vote = first_match.get("vote_average")
    rating = round(float(raw_vote), 1) if isinstance(raw_vote, (int, float)) else 0.0

    poster_path = str(
        first_match.get("poster_path") or details.get("poster_path") or ""
    ).strip()
    poster_url = f"{TMDB_IMG_BASE}{poster_path}" if poster_path else ""

    streaming = _fetch_watch_providers(tmdb_id, media_type, settings.region)

    return EnrichedRecommendation(
        title=resolved_title,
        media_type=media_type,
        year=resolved_year,
        rating=rating,
        overview=overview,
        match_reason=match_reason,
        is_wildcard=is_wildcard,
        genres=genres,
        streaming=streaming,
        poster_url=poster_url,
        tmdb_id=tmdb_id,
    )


def backfill_missing_ids(
    records: list[TitleRecord],
    settings: TasteSettings,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> BackfillReport:
    report = BackfillReport()
    total = len(records)

    for idx, rec in enumerate(records, start=1):
        report.scanned += 1
        if on_progress is not None:
            on_progress(idx, total, f"Checking ({idx}/{total}): {rec.title}")

        if rec.tmdb_id is not None and rec.imdb_id is not None:
            report.skipped_complete += 1
            continue

        tmdb_id = rec.tmdb_id
        resolved_year = rec.release_year

        try:
            if tmdb_id is None:
                enriched = search_and_enrich(
                    title=rec.title,
                    media_type=rec.media_type,
                    match_reason=rec.reason or "ID lookup",
                    is_wildcard=rec.is_wildcard,
                    settings=settings,
                    year=rec.release_year,
                )
                if enriched is not None and enriched.tmdb_id is not None:
                    tmdb_id = enriched.tmdb_id
                    report.tmdb_found += 1
                    if resolved_year is None:
                        resolved_year = enriched.year
                else:
                    report.errors.append(
                        f"No TMDB match: {rec.title} ({rec.media_type})"
                    )

            imdb_id = rec.imdb_id
            if imdb_id is None and tmdb_id is not None:
                fetched_imdb = fetch_imdb_id_from_tmdb(tmdb_id, rec.media_type)
                if fetched_imdb:
                    imdb_id = fetched_imdb
                    report.imdb_found += 1

            if (
                tmdb_id != rec.tmdb_id
                or imdb_id != rec.imdb_id
                or resolved_year != rec.release_year
            ):
                report.updated_records.append(
                    TitleRecord(
                        id=rec.id,
                        title=rec.title,
                        media_type=rec.media_type,
                        release_year=resolved_year,
                        rating=rec.rating,
                        notes=rec.notes,
                        review_text=rec.review_text,
                        status=rec.status,
                        is_wildcard=rec.is_wildcard,
                        reason=rec.reason,
                        imdb_id=imdb_id,
                        tmdb_id=tmdb_id,
                    )
                )
        except Exception as exc:
            report.errors.append(f"Error on '{rec.title}': {exc}")

    return report
