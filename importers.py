from collections.abc import Callable
import csv
import io
import json
import re
from db import upsert_titles_batch
from models import (
    MediaType,
    TitleRecord,
    TitleStatus,
    normalize_rating,
    rating_to_status,
)

RecordProgressFn = Callable[[int, int, str], None] | None


def _parse_optional_float(raw: object) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return normalize_rating(float(text))
    except ValueError:
        return None


def _parse_optional_int(raw: object) -> int | None:
    if raw is None:
        return None
    match = re.search(r"\d{4}", str(raw).strip())
    if not match:
        return None
    return int(match.group(0))


def _parse_duration_seconds(raw: object) -> int:
    if raw is None:
        return 0
    parts = str(raw).strip().split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        if len(parts) == 1 and parts[0].isdigit():
            return int(parts[0])
    except ValueError:
        return 0
    return 0


def _split_netflix_series(raw_title: str) -> tuple[MediaType, str]:
    parts = [p.strip() for p in raw_title.split(":")]
    if len(parts) >= 3 and re.search(
        r"\b(?:season|part|series|volume|vol\.?|episode|limited series)\b",
        parts[1],
        re.I,
    ):
        return "tv", parts[0]
    if len(parts) >= 2 and re.search(
        r"^(?:(?:season|series|part)\s*(?:#?\d+|one|two|three|four|five|six)|limited series)\b",
        parts[1],
        re.I,
    ):
        return "tv", parts[0]
    return "movie", raw_title.strip()


def _detect_csv_kind(filename: str, raw_bytes: bytes) -> str:
    lower_name = filename.strip().lower()
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    headers = {h.strip() for h in next(reader, []) if h and h.strip()}

    if {"Title Name", "Rating Type"} <= headers or {
        "Title Name",
        "Thumbs Value",
    } <= headers:
        return "netflix_ratings"
    if "Supplemental Video Type" in headers or {"Start Time", "Duration"} <= headers:
        return "netflix_viewing"
    if {"Const", "Your Rating"} <= headers or "Title Type" in headers:
        return "imdb_ratings"

    if "rating" in lower_name:
        return "netflix_ratings" if "netflix" in lower_name else "imdb_ratings"
    if "netflix" in lower_name:
        return "netflix_viewing"
    return "imdb_ratings"


def import_imdb_ratings_csv(
    file_bytes: bytes,
    on_record_progress: RecordProgressFn = None,
) -> int:
    text = file_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    records: list[TitleRecord] = []

    for row in reader:
        title = str(row.get("Title") or "").strip()
        if not title:
            continue

        title_type = str(row.get("Title Type") or "").lower()
        media_type: MediaType = (
            "tv" if ("tv" in title_type or "series" in title_type) else "movie"
        )
        year = _parse_optional_int(row.get("Year"))
        rating = _parse_optional_float(row.get("Your Rating"))
        imdb_id = str(row.get("Const") or "").strip() or None

        records.append(
            TitleRecord(
                title=title,
                media_type=media_type,
                release_year=year,
                rating=rating,
                status=rating_to_status(rating, default_unrated="watched"),
                imdb_id=imdb_id,
            )
        )

    return upsert_titles_batch(records, on_progress=on_record_progress)


def import_netflix_viewing_csv(
    file_bytes: bytes,
    profile_name: str = "",
    min_duration_seconds: int = 60,
    on_record_progress: RecordProgressFn = None,
) -> int:
    text = file_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    target_profile = profile_name.strip().lower()
    seen_entries: set[str] = set()
    records: list[TitleRecord] = []

    for row in reader:
        if target_profile:
            row_profile = str(row.get("Profile Name") or "").strip().lower()
            if row_profile != target_profile:
                continue

        supplemental = str(row.get("Supplemental Video Type") or "").strip()
        if supplemental:
            continue

        if _parse_duration_seconds(row.get("Duration")) < min_duration_seconds:
            continue

        raw_title = str(
            row.get("Title Name") or row.get("Title") or row.get("Show Name") or ""
        ).strip()
        if not raw_title:
            continue

        media_type, clean_title = _split_netflix_series(raw_title)
        dedupe_key = f"{media_type}::{clean_title.lower()}"
        if dedupe_key in seen_entries:
            continue
        seen_entries.add(dedupe_key)

        records.append(
            TitleRecord(
                title=clean_title,
                media_type=media_type,
                rating=None,
                status="watched",
                notes="Imported from Netflix viewing history",
            )
        )

    return upsert_titles_batch(records, on_progress=on_record_progress)


def import_netflix_ratings_csv(
    file_bytes: bytes,
    profile_name: str = "",
    on_record_progress: RecordProgressFn = None,
) -> int:
    text = file_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    target_profile = profile_name.strip().lower()
    records: list[TitleRecord] = []

    for row in reader:
        if target_profile:
            row_profile = str(row.get("Profile Name") or "").strip().lower()
            if row_profile != target_profile:
                continue

        raw_title = str(
            row.get("Title Name") or row.get("Title") or row.get("Show Name") or ""
        ).strip()
        if not raw_title:
            continue

        media_type, clean_title = _split_netflix_series(raw_title)
        rating_type = str(row.get("Rating Type") or "").strip().lower()
        star_raw = str(row.get("Star Value") or "").strip()
        thumb_raw = (
            str(
                row.get("Thumbs Value")
                or row.get("Thumb Rating")
                or row.get("Rating")
                or ""
            )
            .strip()
            .lower()
        )

        status: TitleStatus = "watched"
        rating: float | None = None

        if rating_type == "star" and star_raw:
            try:
                star_val = float(star_raw)
            except ValueError:
                star_val = None
            if star_val is not None:
                rating = normalize_rating(star_val * 2.0)
                status = rating_to_status(rating, default_unrated="watched")
        elif thumb_raw in ("3", "thumbs_up_double", "love"):
            rating = 9.5
            status = "liked"
        elif thumb_raw in ("2", "thumbs_up", "like", "liked"):
            rating = 8.5
            status = "liked"
        elif thumb_raw in ("1", "thumbs_down", "dislike", "disliked"):
            rating = 3.0
            status = "disliked"
        elif thumb_raw in ("0", "none", ""):
            rating = None
            status = "watched"
        else:
            rating = _parse_optional_float(thumb_raw)
            status = rating_to_status(rating, default_unrated="watched")

        records.append(
            TitleRecord(
                title=clean_title,
                media_type=media_type,
                rating=rating,
                status=status,
                notes="Imported from Netflix ratings",
            )
        )

    return upsert_titles_batch(records, on_progress=on_record_progress)


def import_reviews_json(
    file_bytes: bytes,
    on_record_progress: RecordProgressFn = None,
) -> int:
    parsed = json.loads(file_bytes.decode("utf-8", errors="replace"))
    if not isinstance(parsed, list):
        raise ValueError("Expected a JSON list of review objects.")

    records: list[TitleRecord] = []
    for raw_item in parsed:
        if not isinstance(raw_item, dict):
            continue
        title = str(raw_item.get("title") or "").strip()
        if not title:
            continue

        raw_media = str(raw_item.get("media_type") or "").strip().lower()
        media_type: MediaType = "tv" if raw_media == "tv" else "movie"
        year = _parse_optional_int(raw_item.get("year"))
        rating = _parse_optional_float(raw_item.get("rating"))
        review_text = str(raw_item.get("review_text") or "").strip()
        notes = str(raw_item.get("notes") or "").strip()

        records.append(
            TitleRecord(
                title=title,
                media_type=media_type,
                release_year=year,
                rating=rating,
                notes=notes,
                review_text=review_text,
                status=rating_to_status(rating, default_unrated="watched"),
            )
        )

    return upsert_titles_batch(records, on_progress=on_record_progress)


def import_file_bytes(
    filename: str,
    raw_bytes: bytes,
    nf_profile: str = "",
    on_record_progress: RecordProgressFn = None,
) -> tuple[str, int]:
    """Routes a single uploaded or folder-scanned file to the appropriate importer."""
    lower_name = filename.strip().lower()

    if lower_name.endswith(".json"):
        return "import_reviews_json", import_reviews_json(
            raw_bytes, on_record_progress=on_record_progress
        )
    if lower_name.endswith(".csv"):
        kind = _detect_csv_kind(filename, raw_bytes)
        if kind == "netflix_ratings":
            return (
                "import_netflix_ratings_csv",
                import_netflix_ratings_csv(
                    raw_bytes,
                    profile_name=nf_profile,
                    on_record_progress=on_record_progress,
                ),
            )
        if kind == "netflix_viewing":
            return (
                "import_netflix_viewing_csv",
                import_netflix_viewing_csv(
                    raw_bytes,
                    profile_name=nf_profile,
                    on_record_progress=on_record_progress,
                ),
            )
        return "import_imdb_ratings_csv", import_imdb_ratings_csv(
            raw_bytes, on_record_progress=on_record_progress
        )

    raise ValueError(f"Unsupported file extension for '{filename}'")
