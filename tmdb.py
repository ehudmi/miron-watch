# tmdb.py
import os
import requests
from models import EnrichedRecommendation, MediaType, TasteSettings

BASE_URL = "https://api.themoviedb.org/3"
IMAGE_BASE = "https://image.tmdb.org/t/p/w500"


def _headers() -> dict[str, str]:
    token = os.environ.get("TMDB_BEARER_TOKEN", "")
    return {"Authorization": f"Bearer {token}", "accept": "application/json"}


def _violates_hard_rules(details: dict[str, object], settings: TasteSettings) -> bool:
    countries_upper = {c.upper() for c in settings.excluded_countries}
    langs_lower = {l.lower() for l in settings.excluded_languages}

    orig_lang = str(details.get("original_language") or "").lower()
    if orig_lang in langs_lower:
        return True

    raw_origin = details.get("origin_country")
    origin_countries = (
        {str(c).upper() for c in raw_origin} if isinstance(raw_origin, list) else set()
    )

    raw_prod = details.get("production_countries")
    prod_countries: set[str] = set()
    if isinstance(raw_prod, list):
        for entry in raw_prod:
            if isinstance(entry, dict) and entry.get("iso_3166_1"):
                prod_countries.add(str(entry["iso_3166_1"]).upper())

    return bool((origin_countries | prod_countries) & countries_upper)


def search_and_enrich(
    title: str,
    media_type: MediaType,
    match_reason: str,
    is_wildcard: bool,
    settings: TasteSettings,
    year: int | None = None,
    imdb_id: str | None = None,
) -> EnrichedRecommendation | None:
    kind: MediaType = "tv" if media_type == "tv" else "movie"
    tmdb_id: int | None = None

    if imdb_id:
        find_resp = requests.get(
            f"{BASE_URL}/find/{imdb_id}",
            headers=_headers(),
            params={"external_source": "imdb_id"},
            timeout=10,
        )
        find_resp.raise_for_status()
        bucket_key = "tv_results" if kind == "tv" else "movie_results"
        raw_bucket = find_resp.json().get(bucket_key, [])
        if (
            isinstance(raw_bucket, list)
            and raw_bucket
            and isinstance(raw_bucket[0], dict)
        ):
            tmdb_id = int(raw_bucket[0]["id"])

    if tmdb_id is None:
        params: dict[str, str | int | bool] = {"query": title, "include_adult": False}
        if year is not None:
            params["first_air_date_year" if kind == "tv" else "year"] = year
        resp = requests.get(
            f"{BASE_URL}/search/{kind}", headers=_headers(), params=params, timeout=10
        )
        resp.raise_for_status()
        raw_results = resp.json().get("results", [])
        if (
            not isinstance(raw_results, list)
            or not raw_results
            or not isinstance(raw_results[0], dict)
        ):
            return None
        tmdb_id = int(raw_results[0]["id"])

    details_resp = requests.get(
        f"{BASE_URL}/{kind}/{tmdb_id}", headers=_headers(), timeout=10
    )
    details_resp.raise_for_status()
    details: dict[str, object] = details_resp.json()

    if _violates_hard_rules(details, settings):
        return None

    prov_resp = requests.get(
        f"{BASE_URL}/{kind}/{tmdb_id}/watch/providers", headers=_headers(), timeout=10
    )
    prov_resp.raise_for_status()
    prov_json = prov_resp.json()
    region_results = prov_json.get("results", {}) if isinstance(prov_json, dict) else {}
    region_data = (
        region_results.get(settings.region, {})
        if isinstance(region_results, dict)
        else {}
    )
    raw_flatrate = (
        region_data.get("flatrate", []) if isinstance(region_data, dict) else []
    )
    streaming: list[str] = [
        str(p["provider_name"])
        for p in raw_flatrate
        if isinstance(p, dict) and p.get("provider_name")
    ]

    raw_genres = details.get("genres")
    genres: list[str] = (
        [str(g["name"]) for g in raw_genres if isinstance(g, dict) and g.get("name")]
        if isinstance(raw_genres, list)
        else []
    )

    poster_path_raw = details.get("poster_path")
    poster_url = (
        f"{IMAGE_BASE}{poster_path_raw}"
        if isinstance(poster_path_raw, str) and poster_path_raw
        else None
    )

    date_raw = str(details.get("release_date") or details.get("first_air_date") or "")
    parsed_year = (
        int(date_raw[:4]) if len(date_raw) >= 4 and date_raw[:4].isdigit() else year
    )

    raw_vote = details.get("vote_average", 0.0)
    vote_avg = round(float(raw_vote), 1) if isinstance(raw_vote, (int, float)) else 0.0

    resolved_title = str(details.get("title") or details.get("name") or title)

    return EnrichedRecommendation(
        tmdb_id=tmdb_id,
        media_type=kind,
        title=resolved_title,
        year=parsed_year,
        overview=str(details.get("overview") or ""),
        rating=vote_avg,
        genres=genres,
        poster_url=poster_url,
        streaming=streaming,
        match_reason=match_reason,
        is_wildcard=is_wildcard,
    )
