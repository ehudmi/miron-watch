import csv
import io
import json
import re
from db import upsert_title
from models import MediaType, TitleRecord, TitleStatus


def _parse_optional_float(raw: object) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_optional_int(raw: object) -> int | None:
    if raw is None:
        return None
    match = re.search(r"\d{4}", str(raw).strip())
    if not match:
        return None
    return int(match.group(0))


def _infer_status_from_rating(rating: float | None) -> TitleStatus:
    if rating is None:
        return "watched"
    if rating >= 7.5:
        return "liked"
    if rating <= 4.0:
        return "disliked"
    return "watched"


def _split_netflix_series(raw_title: str) -> tuple[MediaType, str]:
    parts = [p.strip() for p in raw_title.split(":")]
    if len(parts) >= 3 and re.search(
        r"season|part|series|volume|episode", parts[1], re.I
    ):
        return "tv", parts[0]
    return "movie", raw_title.strip()


def import_imdb_ratings_csv(file_bytes: bytes) -> int:
    text = file_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    count = 0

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

        upsert_title(
            TitleRecord(
                title=title,
                media_type=media_type,
                release_year=year,
                rating=rating,
                status=_infer_status_from_rating(rating),
                imdb_id=imdb_id,
            )
        )
        count += 1
    return count


def import_netflix_viewing_csv(file_bytes: bytes, profile_name: str = "") -> int:
    text = file_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    target_profile = profile_name.strip().lower()
    seen_entries: set[str] = set()
    count = 0

    for row in reader:
        if target_profile:
            row_profile = str(row.get("Profile Name") or "").strip().lower()
            if row_profile != target_profile:
                continue

        raw_title = str(row.get("Title") or row.get("Show Name") or "").strip()
        if not raw_title:
            continue

        media_type, clean_title = _split_netflix_series(raw_title)
        dedupe_key = f"{media_type}::{clean_title.lower()}"
        if dedupe_key in seen_entries:
            continue
        seen_entries.add(dedupe_key)

        upsert_title(
            TitleRecord(
                title=clean_title,
                media_type=media_type,
                status="watched",
                notes="Imported from Netflix viewing history",
            )
        )
        count += 1
    return count


def import_netflix_ratings_csv(file_bytes: bytes, profile_name: str = "") -> int:
    text = file_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    target_profile = profile_name.strip().lower()
    count = 0

    for row in reader:
        if target_profile:
            row_profile = str(row.get("Profile Name") or "").strip().lower()
            if row_profile != target_profile:
                continue

        raw_title = str(row.get("Title") or row.get("Show Name") or "").strip()
        if not raw_title:
            continue

        media_type, clean_title = _split_netflix_series(raw_title)
        thumb_raw = (
            str(row.get("Thumb Rating") or row.get("Rating") or "").strip().lower()
        )

        if thumb_raw in ("2", "thumbs_up", "like", "liked", "love"):
            status: TitleStatus = "liked"
            rating: float | None = 8.5
        elif thumb_raw in ("1", "thumbs_down", "dislike", "disliked"):
            status = "disliked"
            rating = 3.0
        else:
            status = "watched"
            rating = _parse_optional_float(thumb_raw)

        upsert_title(
            TitleRecord(
                title=clean_title,
                media_type=media_type,
                rating=rating,
                status=status,
                notes="Imported from Netflix ratings",
            )
        )
        count += 1
    return count


def import_reviews_json(file_bytes: bytes) -> int:
    parsed = json.loads(file_bytes.decode("utf-8", errors="replace"))
    if not isinstance(parsed, list):
        raise ValueError("Expected a JSON list of review objects.")

    count = 0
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

        upsert_title(
            TitleRecord(
                title=title,
                media_type=media_type,
                release_year=year,
                rating=rating,
                notes=notes,
                review_text=review_text,
                status=_infer_status_from_rating(rating),
            )
        )
        count += 1
    return count


def import_file_bytes(
    filename: str,
    raw_bytes: bytes,
    nf_profile: str = "",
) -> tuple[str, int]:
    """Routes a single uploaded or folder-scanned file to the appropriate importer."""
    lower_name = filename.strip().lower()

    if lower_name.endswith(".json"):
        return "import_reviews_json", import_reviews_json(raw_bytes)
    if lower_name.endswith(".csv"):
        if "rating" in lower_name:
            if "netflix" in lower_name:
                return (
                    "import_netflix_ratings_csv",
                    import_netflix_ratings_csv(raw_bytes, profile_name=nf_profile),
                )
            return "import_imdb_ratings_csv", import_imdb_ratings_csv(raw_bytes)
        if "netflix" in lower_name:
            return (
                "import_netflix_viewing_csv",
                import_netflix_viewing_csv(raw_bytes, profile_name=nf_profile),
            )
        return (
            "import_imdb_ratings_csv (fallback)",
            import_imdb_ratings_csv(raw_bytes),
        )

    raise ValueError(f"Unsupported file extension for '{filename}'")
