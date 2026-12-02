import json
import sqlite3
from typing import cast
from config import DB_PATH
from models import MediaType, TasteSettings, TitleRecord, TitleStatus


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _normalize_media_type(value: str | None) -> MediaType:
    return "tv" if (value or "").strip().lower() == "tv" else "movie"


def _normalize_status(value: str | None) -> TitleStatus:
    cleaned = (value or "").strip().lower()
    if cleaned in ("liked", "watched", "disliked", "recommended"):
        return cast(TitleStatus, cleaned)
    return "watched"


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
        rows = conn.execute("SELECT key, value FROM settings").fetchall()

    for row in rows:
        try:
            raw_map[str(row["key"])] = json.loads(str(row["value"]))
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
                [l.strip().lower() for l in settings.excluded_languages if l.strip()]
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
    if record.imdb_id:
        row = conn.execute(
            "SELECT id FROM titles WHERE imdb_id = ? LIMIT 1",
            (record.imdb_id,),
        ).fetchone()
        if row is not None:
            return int(row["id"])

    if record.release_year is not None:
        row = conn.execute(
            """
            SELECT id FROM titles
            WHERE media_type = ? AND LOWER(TRIM(title)) = LOWER(TRIM(?)) AND release_year = ?
            LIMIT 1
            """,
            (record.media_type, record.title, record.release_year),
        ).fetchone()
        if row is not None:
            return int(row["id"])

    # Fallback when year is missing or an earlier row has NULL year
    row = conn.execute(
        """
        SELECT id FROM titles
        WHERE media_type = ? AND LOWER(TRIM(title)) = LOWER(TRIM(?))
          AND (release_year = ? OR release_year IS NULL OR ? IS NULL)
        ORDER BY CASE WHEN release_year IS NOT NULL THEN 0 ELSE 1 END, id ASC
        LIMIT 1
        """,
        (record.media_type, record.title, record.release_year, record.release_year),
    ).fetchone()
    return int(row["id"]) if row is not None else None


def upsert_title(record: TitleRecord) -> None:
    clean_title = record.title.strip()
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
    query = "SELECT * FROM titles"
    params: list[str] = []
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        query += f" WHERE status IN ({placeholders})"
        params.extend(statuses)
    query += " ORDER BY rating DESC, id DESC"

    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()

    records: list[TitleRecord] = []
    for row in rows:
        year_val = row["release_year"]
        rating_val = row["rating"]
        tmdb_val = row["tmdb_id"]
        records.append(
            TitleRecord(
                title=str(row["title"]),
                media_type=_normalize_media_type(row["media_type"]),
                release_year=(
                    int(year_val) if isinstance(year_val, (int, float)) else None
                ),
                rating=(
                    float(rating_val) if isinstance(rating_val, (int, float)) else None
                ),
                notes=str(row["notes"] or ""),
                review_text=str(row["review_text"] or ""),
                status=_normalize_status(row["status"]),
                is_wildcard=bool(row["is_wildcard"]),
                reason=str(row["reason"] or ""),
                imdb_id=str(row["imdb_id"]) if row["imdb_id"] else None,
                tmdb_id=int(tmdb_val) if isinstance(tmdb_val, (int, float)) else None,
            )
        )
    return records
