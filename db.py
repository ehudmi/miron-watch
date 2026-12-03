import json
import re
import sqlite3
from typing import cast
from config import DB_PATH
from models import MediaType, TasteSettings, TitleRecord, TitleStatus


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    return conn


def _normalize_media_type(value: object) -> MediaType:
    return "tv" if str(value or "").strip().lower() == "tv" else "movie"


def _normalize_status(value: object) -> TitleStatus:
    cleaned = str(value or "").strip().lower()
    if cleaned in ("liked", "watched", "disliked", "recommended"):
        return cast(TitleStatus, cleaned)
    return "watched"


def strip_season_suffix(title: str, media_type: MediaType) -> str:
    cleaned = title.strip()
    if media_type != "tv":
        return cleaned

    patterns = [
        r"(?:,?\s*[-–—:]\s*|\s+)(?:season|series|part|volume|vol\.?)\s*(?:#?\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b.*$",
        r"\s*\((?:season|series|part|volume|vol\.?)\s*[^)]*\)\s*$",
        r"\s*\[(?:season|series|part|volume|vol\.?)\s*[^\]]*\]\s*$",
        r"\s+s\d{1,2}(?:e\d{1,2})?\b.*$",
        r"\s*[-–—:]\s*(?:behind the scenes|making of|bonus(?:\s+\w+)?|specials?(?:\s+\w+)?|extras?|featurette|deleted scenes|bloopers|recap)\b.*$",
        r"\s*[\(\[](?:behind the scenes|making of|bonus(?:\s+\w+)?|specials?(?:\s+\w+)?|extras?|featurette|deleted scenes|bloopers|recap)[^\)\]]*[\)\]]\s*$",
    ]
    for pat in patterns:
        cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE).strip(" -–—:;,")
    return cleaned or title.strip()


def init_db() -> None:
    defaults = TasteSettings()
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS titles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                imdb_id TEXT,
                tmdb_id INTEGER,
                media_type TEXT NOT NULL,
                title TEXT NOT NULL,
                release_year INTEGER,
                rating REAL,
                notes TEXT DEFAULT '',
                review_text TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'watched',
                is_wildcard INTEGER NOT NULL DEFAULT 0,
                reason TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(media_type, title, release_year)
            )
            """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """)
        initial_settings: dict[str, str] = {
            "surprise_pct": json.dumps(defaults.surprise_pct),
            "region": json.dumps(defaults.region),
            "excluded_countries": json.dumps(defaults.excluded_countries),
            "excluded_languages": json.dumps(defaults.excluded_languages),
            "excluded_notes": json.dumps(defaults.excluded_notes),
        }
        for key, raw_json in initial_settings.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, raw_json),
            )


def load_settings() -> TasteSettings:
    defaults = TasteSettings()
    raw_map: dict[str, object] = {}

    with get_conn() as conn:
        rows: list[tuple[object, object]] = conn.execute(
            "SELECT key, value FROM settings"
        ).fetchall()

    for key_raw, val_raw in rows:
        try:
            raw_map[str(key_raw)] = json.loads(str(val_raw))
        except json.JSONDecodeError:
            continue

    raw_surprise = raw_map.get("surprise_pct", defaults.surprise_pct)
    surprise_pct = (
        int(raw_surprise)
        if isinstance(raw_surprise, (int, float)) and not isinstance(raw_surprise, bool)
        else defaults.surprise_pct
    )
    surprise_pct = max(0, min(100, surprise_pct))

    raw_region = raw_map.get("region", defaults.region)
    region = (
        str(raw_region).strip().upper()
        if isinstance(raw_region, str) and raw_region.strip()
        else defaults.region
    )

    raw_countries = raw_map.get("excluded_countries", defaults.excluded_countries)
    excluded_countries = (
        [str(c).strip().upper() for c in raw_countries if str(c).strip()]
        if isinstance(raw_countries, list)
        else defaults.excluded_countries
    )

    raw_langs = raw_map.get("excluded_languages", defaults.excluded_languages)
    excluded_languages = (
        [str(lang).strip().lower() for lang in raw_langs if str(lang).strip()]
        if isinstance(raw_langs, list)
        else defaults.excluded_languages
    )

    raw_notes = raw_map.get("excluded_notes", defaults.excluded_notes)
    excluded_notes = (
        str(raw_notes) if isinstance(raw_notes, str) else defaults.excluded_notes
    )

    return TasteSettings(
        surprise_pct=surprise_pct,
        region=region,
        excluded_countries=excluded_countries,
        excluded_languages=excluded_languages,
        excluded_notes=excluded_notes,
    )


def save_settings(settings: TasteSettings) -> None:
    pairs: list[tuple[str, str]] = [
        ("surprise_pct", json.dumps(max(0, min(100, int(settings.surprise_pct))))),
        ("region", json.dumps(settings.region.strip().upper() or "IL")),
        (
            "excluded_countries",
            json.dumps(
                [c.strip().upper() for c in settings.excluded_countries if c.strip()]
            ),
        ),
        (
            "excluded_languages",
            json.dumps(
                [
                    lang.strip().lower()
                    for lang in settings.excluded_languages
                    if lang.strip()
                ]
            ),
        ),
        ("excluded_notes", json.dumps(settings.excluded_notes.strip())),
    ]
    with get_conn() as conn:
        for key, raw_json in pairs:
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, raw_json),
            )


def _find_existing_id(conn: sqlite3.Connection, record: TitleRecord) -> int | None:
    clean_title = strip_season_suffix(record.title, record.media_type)

    if record.imdb_id:
        row: tuple[object] | None = conn.execute(
            "SELECT id FROM titles WHERE imdb_id = ? LIMIT 1",
            (record.imdb_id,),
        ).fetchone()
        if row is not None and isinstance(row[0], (int, float)):
            return int(row[0])

    if record.release_year is not None:
        row_year: tuple[object] | None = conn.execute(
            """
            SELECT id FROM titles
            WHERE media_type = ?
              AND LOWER(TRIM(title)) IN (LOWER(TRIM(?)), LOWER(TRIM(?)))
              AND release_year = ?
            LIMIT 1
            """,
            (record.media_type, record.title, clean_title, record.release_year),
        ).fetchone()
        if row_year is not None and isinstance(row_year[0], (int, float)):
            return int(row_year[0])

    row_fallback: tuple[object] | None = conn.execute(
        """
        SELECT id FROM titles
        WHERE media_type = ?
          AND LOWER(TRIM(title)) IN (LOWER(TRIM(?)), LOWER(TRIM(?)))
          AND (release_year = ? OR release_year IS NULL)
        ORDER BY CASE WHEN release_year IS NOT NULL THEN 0 ELSE 1 END, id ASC
        LIMIT 1
        """,
        (record.media_type, record.title, clean_title, record.release_year),
    ).fetchone()
    if row_fallback is not None and isinstance(row_fallback[0], (int, float)):
        return int(row_fallback[0])
    return None


def upsert_title(record: TitleRecord) -> None:
    clean_title = strip_season_suffix(record.title, record.media_type)
    if not clean_title:
        return

    with get_conn() as conn:
        existing_id = _find_existing_id(conn, record)
        if existing_id is not None:
            conn.execute(
                """
                UPDATE titles SET
                    imdb_id = COALESCE(imdb_id, ?),
                    tmdb_id = COALESCE(tmdb_id, ?),
                    title = CASE WHEN release_year IS NULL AND ? IS NOT NULL THEN ? ELSE title END,
                    release_year = COALESCE(release_year, ?),
                    rating = COALESCE(rating, ?),
                    notes = CASE WHEN notes = '' AND ? != '' THEN ? ELSE notes END,
                    review_text = CASE WHEN review_text = '' AND ? != '' THEN ? ELSE review_text END,
                    status = CASE
                        WHEN status IN ('liked', 'disliked') THEN status
                        WHEN status = 'watched' AND ? IN ('liked', 'disliked') THEN ?
                        WHEN status = 'recommended' AND ? IN ('liked', 'disliked', 'watched') THEN ?
                        ELSE status
                    END,
                    is_wildcard = CASE WHEN is_wildcard = 1 THEN 1 ELSE ? END,
                    reason = CASE WHEN reason = '' AND ? != '' THEN ? ELSE reason END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    record.imdb_id,
                    record.tmdb_id,
                    record.release_year,
                    clean_title,
                    record.release_year,
                    record.rating,
                    record.notes,
                    record.notes,
                    record.review_text,
                    record.review_text,
                    record.status,
                    record.status,
                    record.status,
                    record.status,
                    1 if record.is_wildcard else 0,
                    record.reason,
                    record.reason,
                    existing_id,
                ),
            )
            return

        conn.execute(
            """
            INSERT INTO titles (
                imdb_id, tmdb_id, media_type, title, release_year, rating,
                notes, review_text, status, is_wildcard, reason
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.imdb_id,
                record.tmdb_id,
                record.media_type,
                clean_title,
                record.release_year,
                record.rating,
                record.notes,
                record.review_text,
                record.status,
                1 if record.is_wildcard else 0,
                record.reason,
            ),
        )


def list_titles(statuses: list[TitleStatus] | None = None) -> list[TitleRecord]:
    query = (
        "SELECT id, imdb_id, tmdb_id, media_type, title, release_year, rating, "
        "notes, review_text, status, is_wildcard, reason FROM titles"
    )
    params: list[str] = []
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        query += f" WHERE status IN ({placeholders})"
        params.extend(statuses)
    query += " ORDER BY rating DESC, id DESC"

    with get_conn() as conn:
        rows: list[tuple[object, ...]] = conn.execute(query, params).fetchall()

    records: list[TitleRecord] = []
    for r in rows:
        row_id = int(r[0]) if isinstance(r[0], (int, float)) else None
        imdb_id = str(r[1]).strip() if r[1] else None
        tmdb_id = int(r[2]) if isinstance(r[2], (int, float)) else None
        media_type = _normalize_media_type(r[3])
        title = str(r[4] or "")
        release_year = int(r[5]) if isinstance(r[5], (int, float)) else None
        rating = float(r[6]) if isinstance(r[6], (int, float)) else None
        notes = str(r[7] or "")
        review_text = str(r[8] or "")
        status = _normalize_status(r[9])
        is_wildcard = bool(r[10])
        reason = str(r[11] or "")

        records.append(
            TitleRecord(
                id=row_id,
                imdb_id=imdb_id,
                tmdb_id=tmdb_id,
                media_type=media_type,
                title=title,
                release_year=release_year,
                rating=rating,
                notes=notes,
                review_text=review_text,
                status=status,
                is_wildcard=is_wildcard,
                reason=reason,
            )
        )
    return records


def delete_title_by_id(title_id: int) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM titles WHERE id = ?", (title_id,))


def clear_all_titles() -> int:
    with get_conn() as conn:
        cursor = conn.execute("DELETE FROM titles")
        return cursor.rowcount


def consolidate_tv_series() -> int:
    merged_count = 0
    with get_conn() as conn:
        rows: list[tuple[object, ...]] = conn.execute("""
            SELECT id, imdb_id, tmdb_id, title, release_year, rating,
                   notes, review_text, status
            FROM titles
            WHERE media_type = 'tv'
            ORDER BY id ASC
            """).fetchall()

        groups: dict[str, list[tuple[object, ...]]] = {}
        for r in rows:
            raw_title = str(r[3] or "")
            base_title = strip_season_suffix(raw_title, "tv")
            groups.setdefault(base_title.lower(), []).append(r)

        for _, group_rows in groups.items():
            first_title = str(group_rows[0][3] or "").strip()
            clean_series_title = strip_season_suffix(first_title, "tv")
            if len(group_rows) == 1 and first_title == clean_series_title:
                continue

            primary_id_raw = group_rows[0][0]
            if not isinstance(primary_id_raw, (int, float)):
                continue
            primary_id = int(primary_id_raw)

            years = [int(r[4]) for r in group_rows if isinstance(r[4], (int, float))]
            best_year = min(years) if years else None

            ratings = [
                float(r[5]) for r in group_rows if isinstance(r[5], (int, float))
            ]
            best_rating = max(ratings) if ratings else None

            imdb_ids = [str(r[1]).strip() for r in group_rows if r[1]]
            tmdb_ids = [int(r[2]) for r in group_rows if isinstance(r[2], (int, float))]

            notes_list = [
                str(r[6]).strip() for r in group_rows if str(r[6] or "").strip()
            ]
            reviews_list = [
                str(r[7]).strip() for r in group_rows if str(r[7] or "").strip()
            ]

            statuses = {str(r[8] or "watched").lower() for r in group_rows}
            if "liked" in statuses:
                final_status = "liked"
            elif "disliked" in statuses:
                final_status = "disliked"
            elif "watched" in statuses:
                final_status = "watched"
            else:
                final_status = "recommended"

            joined_notes = " | ".join(dict.fromkeys(notes_list))
            joined_reviews = "\n---\n".join(dict.fromkeys(reviews_list))

            conn.execute(
                """
                UPDATE titles SET
                    title = ?,
                    release_year = COALESCE(?, release_year),
                    rating = COALESCE(?, rating),
                    imdb_id = COALESCE(?, imdb_id),
                    tmdb_id = COALESCE(?, tmdb_id),
                    notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                    review_text = CASE WHEN ? != '' THEN ? ELSE review_text END,
                    status = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    clean_series_title,
                    best_year,
                    best_rating,
                    imdb_ids[0] if imdb_ids else None,
                    tmdb_ids[0] if tmdb_ids else None,
                    joined_notes,
                    joined_notes,
                    joined_reviews,
                    joined_reviews,
                    final_status,
                    primary_id,
                ),
            )

            for dup in group_rows[1:]:
                if isinstance(dup[0], (int, float)):
                    conn.execute("DELETE FROM titles WHERE id = ?", (int(dup[0]),))
                    merged_count += 1

    return merged_count
