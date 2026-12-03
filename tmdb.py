from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import os
import re
from typing import cast
import requests
from models import (
    EnrichedRecommendation,
    MediaType,
    TasteSettings,
    TitleRecord,
    TmdbCandidate,
)

TMDB_BASE_URL = "https://api.themoviedb.org/3"
TMDB_IMG_BASE = "https://image.tmdb.org/t/p/w500"


@dataclass
class UnmatchedTitleEntry:
    record: TitleRecord
    candidates: list[TmdbCandidate] = field(default_factory=list)
    reason: str = "No confident TMDB match"


@dataclass
class BackfillReport:
    updated_records: list[TitleRecord] = field(default_factory=list)
    unmatched: list[UnmatchedTitleEntry] = field(default_factory=list)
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


def _clean_search_title(title: str) -> str:
    cleaned = re.sub(r"\s*\([^)]*subtitled[^)]*\)", "", title, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"(?:,?\s*[-–—:]\s*|\s+)(?:season|series|part|volume|vol\.?)\s*(?:#?\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b.*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned.strip(" -–—:;,") or title.strip()


def _extract_year(item: dict[str, object], media_type: MediaType) -> int | None:
    date_key = "first_air_date" if media_type == "tv" else "release_date"
    raw_date = str(item.get(date_key) or "").strip()
    if len(raw_date) >= 4 and raw_date[:4].isdigit():
        return int(raw_date[:4])
    return None


def _fetch_watch_providers(
    session: requests.Session,
    headers: dict[str, str],
    tmdb_id: int,
    media_type: MediaType,
    region: str,
) -> list[str]:
    endpoint = "tv" if media_type == "tv" else "movie"
    url = f"{TMDB_BASE_URL}/{endpoint}/{tmdb_id}/watch/providers"
    resp = session.get(url, headers=headers, timeout=8)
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


def fetch_imdb_id_from_tmdb(
    tmdb_id: int,
    media_type: MediaType,
    session: requests.Session | None = None,
    headers: dict[str, str] | None = None,
) -> str | None:
    req_headers = headers or _tmdb_headers()
    own_session = session is None
    client = session or requests.Session()
    try:
        endpoint = "tv" if media_type == "tv" else "movie"
        url = f"{TMDB_BASE_URL}/{endpoint}/{tmdb_id}/external_ids"
        resp = client.get(url, headers=req_headers, timeout=8)
        if resp.status_code != 200:
            return None
        data: object = resp.json()
        if not isinstance(data, dict):
            return None
        imdb_val = data.get("imdb_id")
        if isinstance(imdb_val, str) and imdb_val.strip().startswith("tt"):
            return imdb_val.strip()
        return None
    finally:
        if own_session:
            client.close()


def _parse_candidate(
    item: dict[str, object], mtype: MediaType, fallback_title: str
) -> TmdbCandidate | None:
    raw_id = item.get("id")
    if not isinstance(raw_id, (int, float)):
        return None
    cand_title = str(
        item.get("name" if mtype == "tv" else "title")
        or item.get("title")
        or item.get("name")
        or fallback_title
    ).strip()
    cand_year = _extract_year(item, mtype)
    raw_vote = item.get("vote_average")
    cand_rating = (
        round(float(raw_vote), 1)
        if isinstance(raw_vote, (int, float)) and float(raw_vote) > 0
        else None
    )
    poster_path = str(item.get("poster_path") or "").strip()
    poster_url = f"{TMDB_IMG_BASE}{poster_path}" if poster_path else None
    overview = str(item.get("overview") or "").strip()
    return TmdbCandidate(
        tmdb_id=int(raw_id),
        media_type=mtype,
        title=cand_title,
        year=cand_year,
        rating=cand_rating,
        overview=overview,
        poster_url=poster_url,
    )


def search_candidates(
    title: str,
    media_type: MediaType | None = None,
    year: int | None = None,
    limit: int = 6,
) -> list[TmdbCandidate]:
    """Searches TMDB for candidate matches (Kodi-style picker)."""
    headers = _tmdb_headers()
    types_to_query: list[MediaType] = (
        [media_type, "movie" if media_type == "tv" else "tv"]
        if media_type
        else ["tv", "movie"]
    )
    queries = list(dict.fromkeys([title.strip(), _clean_search_title(title)]))
    candidates: list[TmdbCandidate] = []
    seen: set[tuple[MediaType, int]] = set()

    with requests.Session() as client:
        for mtype in types_to_query:
            for q in queries:
                if not q:
                    continue
                params: dict[str, str | int] = {"query": q, "include_adult": "false"}
                if year is not None:
                    year_param = (
                        "first_air_date_year"
                        if mtype == "tv"
                        else "primary_release_year"
                    )
                    params[year_param] = year

                resp = client.get(
                    f"{TMDB_BASE_URL}/search/{mtype}",
                    headers=headers,
                    params=params,
                    timeout=8,
                )
                if resp.status_code != 200:
                    continue

                payload: object = resp.json()
                results = payload.get("results") if isinstance(payload, dict) else None
                if not isinstance(results, list):
                    continue

                for item in results:
                    if not isinstance(item, dict):
                        continue
                    cand = _parse_candidate(item, mtype, title)
                    if cand is None:
                        continue
                    key = (cand.media_type, cand.tmdb_id)
                    if key in seen:
                        continue
                    seen.add(key)
                    candidates.append(cand)
                    if len(candidates) >= limit:
                        return candidates

    return candidates


def resolve_candidate_record(
    record: TitleRecord,
    candidate: TmdbCandidate,
) -> TitleRecord:
    """Overwrites canonical title, media_type, release_year, tmdb_id, imdb_id, and tmdb_rating."""
    headers = _tmdb_headers()
    with requests.Session() as client:
        imdb_id = record.imdb_id or fetch_imdb_id_from_tmdb(
            candidate.tmdb_id, candidate.media_type, client, headers
        )
    return TitleRecord(
        id=record.id,
        title=candidate.title,
        media_type=candidate.media_type,
        release_year=candidate.year or record.release_year,
        rating=record.rating,
        tmdb_rating=candidate.rating,
        notes=record.notes,
        review_text=record.review_text,
        status=record.status,
        is_wildcard=record.is_wildcard,
        reason=record.reason,
        imdb_id=imdb_id,
        tmdb_id=candidate.tmdb_id,
    )


def _lookup_canonical_match(
    client: requests.Session,
    headers: dict[str, str],
    rec: TitleRecord,
) -> tuple[TmdbCandidate | None, list[TmdbCandidate]]:
    preferred: MediaType = rec.media_type
    secondary: MediaType = "tv" if preferred == "movie" else "movie"
    queries = list(dict.fromkeys([rec.title.strip(), _clean_search_title(rec.title)]))
    collected: list[TmdbCandidate] = []
    seen: set[tuple[MediaType, int]] = set()

    for mtype in (preferred, secondary):
        for q in queries:
            if not q:
                continue
            params: dict[str, str | int] = {"query": q, "include_adult": "false"}
            if rec.release_year is not None:
                year_param = (
                    "first_air_date_year" if mtype == "tv" else "primary_release_year"
                )
                params[year_param] = rec.release_year

            resp = client.get(
                f"{TMDB_BASE_URL}/search/{mtype}",
                headers=headers,
                params=params,
                timeout=8,
            )
            if resp.status_code != 200:
                continue

            payload: object = resp.json()
            results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(results, list):
                continue

            for item in results:
                if not isinstance(item, dict):
                    continue
                cand = _parse_candidate(item, mtype, rec.title)
                if cand is None:
                    continue
                key = (cand.media_type, cand.tmdb_id)
                if key not in seen:
                    seen.add(key)
                    collected.append(cand)

            if collected:
                top = collected[0]
                norm_q = q.lower()
                norm_cand = top.title.lower()
                if (
                    norm_cand == norm_q
                    or norm_cand.startswith(norm_q)
                    or norm_q.startswith(norm_cand)
                ):
                    return top, collected[:6]

    return None, collected[:6]


def search_and_enrich(
    title: str,
    media_type: MediaType,
    match_reason: str,
    is_wildcard: bool,
    settings: TasteSettings,
    year: int | None = None,
) -> EnrichedRecommendation | None:
    headers = _tmdb_headers()
    endpoint = "tv" if media_type == "tv" else "movie"
    params: dict[str, str | int] = {
        "query": _clean_search_title(title),
        "include_adult": "false",
    }
    if year is not None:
        year_param = (
            "first_air_date_year" if media_type == "tv" else "primary_release_year"
        )
        params[year_param] = year

    with requests.Session() as client:
        resp = client.get(
            f"{TMDB_BASE_URL}/search/{endpoint}",
            headers=headers,
            params=params,
            timeout=8,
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

        orig_lang = str(first_match.get("original_language") or "").strip().lower()
        if orig_lang and orig_lang in {
            lang.lower() for lang in settings.excluded_languages
        }:
            return None

        detail_resp = client.get(
            f"{TMDB_BASE_URL}/{endpoint}/{tmdb_id}", headers=headers, timeout=8
        )
        details: dict[str, object] = {}
        if detail_resp.status_code == 200:
            detail_json: object = detail_resp.json()
            if isinstance(detail_json, dict):
                details = cast(dict[str, object], detail_json)

        excluded_countries = {c.upper() for c in settings.excluded_countries}
        if excluded_countries:
            origin_countries_raw = details.get("origin_country")
            if isinstance(origin_countries_raw, list):
                if any(
                    str(c).upper() in excluded_countries for c in origin_countries_raw
                ):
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
        overview = str(
            first_match.get("overview") or details.get("overview") or ""
        ).strip()

        raw_vote = first_match.get("vote_average")
        rating = (
            round(float(raw_vote), 1) if isinstance(raw_vote, (int, float)) else 0.0
        )

        poster_path = str(
            first_match.get("poster_path") or details.get("poster_path") or ""
        ).strip()
        poster_url = f"{TMDB_IMG_BASE}{poster_path}" if poster_path else None

        streaming = _fetch_watch_providers(
            client, headers, tmdb_id, media_type, settings.region
        )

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
    headers = _tmdb_headers()

    pending: list[TitleRecord] = []
    for rec in records:
        report.scanned += 1
        if (
            rec.tmdb_id is not None
            and rec.imdb_id is not None
            and rec.tmdb_rating is not None
        ):
            report.skipped_complete += 1
        else:
            pending.append(rec)

    if on_progress is not None:
        on_progress(
            report.skipped_complete,
            total,
            f"Skipping {report.skipped_complete} complete entries...",
        )

    def _worker(
        rec: TitleRecord,
    ) -> tuple[TitleRecord | None, UnmatchedTitleEntry | None, bool, bool, str | None]:
        got_tmdb = False
        got_imdb = False

        try:
            with requests.Session() as client:
                best_cand, cands = _lookup_canonical_match(client, headers, rec)
                if best_cand is None:
                    return (
                        None,
                        UnmatchedTitleEntry(
                            record=rec,
                            candidates=cands,
                            reason=f"No confident match for '{rec.title}'",
                        ),
                        False,
                        False,
                        f"Needs review: {rec.title} ({rec.media_type})",
                    )

                tmdb_id = best_cand.tmdb_id
                if rec.tmdb_id != tmdb_id:
                    got_tmdb = True

                imdb_id = rec.imdb_id
                if imdb_id is None:
                    fetched_imdb = fetch_imdb_id_from_tmdb(
                        tmdb_id, best_cand.media_type, client, headers
                    )
                    if fetched_imdb:
                        imdb_id = fetched_imdb
                        got_imdb = True

                updated = TitleRecord(
                    id=rec.id,
                    title=best_cand.title,
                    media_type=best_cand.media_type,
                    release_year=best_cand.year or rec.release_year,
                    rating=rec.rating,
                    tmdb_rating=(
                        best_cand.rating
                        if best_cand.rating is not None
                        else rec.tmdb_rating
                    ),
                    notes=rec.notes,
                    review_text=rec.review_text,
                    status=rec.status,
                    is_wildcard=rec.is_wildcard,
                    reason=rec.reason,
                    imdb_id=imdb_id,
                    tmdb_id=tmdb_id,
                )
                return updated, None, got_tmdb, got_imdb, None
        except Exception as exc:
            return None, None, False, False, f"Error on '{rec.title}': {exc}"

    completed_count = report.skipped_complete
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [executor.submit(_worker, rec) for rec in pending]
        for fut in as_completed(futures):
            completed_count += 1
            updated_rec, unmatched_entry, got_tmdb, got_imdb, err_msg = fut.result()
            if updated_rec is not None:
                report.updated_records.append(updated_rec)
            if unmatched_entry is not None:
                report.unmatched.append(unmatched_entry)
            if got_tmdb:
                report.tmdb_found += 1
            if got_imdb:
                report.imdb_found += 1
            if err_msg:
                report.errors.append(err_msg)
            if on_progress is not None:
                label = (
                    updated_rec.title
                    if updated_rec
                    else (err_msg or "Checking entry...")
                )
                on_progress(
                    completed_count, total, f"({completed_count}/{total}) {label}"
                )

    return report
