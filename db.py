from collections.abc import Callable
import json
import sqlite3
import hashlib
from config import DB_PATH
from library_cleanup import (
    normalize_media_type,
    normalize_status,
    strip_season_suffix,
)
from models import (
    FeedbackAction,
    RecommendationFeedback,
    TasteSettings,
    TitleRecord,
    TitleStatus,
    normalize_rating,
)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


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
                tmdb_rating REAL,
                notes TEXT DEFAULT '',
                review_text TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'watched',
                is_wildcard INTEGER NOT NULL DEFAULT 0,
                reason TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(media_type, title, release_year)
            )
            """)
        try:
            conn.execute("ALTER TABLE titles ADD COLUMN tmdb_rating REAL")
        except sqlite3.OperationalError:
            pass

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_titles_lookup
            ON titles (media_type, LOWER(TRIM(title)), release_year)
            """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS recommendation_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tmdb_id INTEGER,
                media_type TEXT NOT NULL,
                title TEXT NOT NULL,
                release_year INTEGER,
                last_action TEXT NOT NULL DEFAULT 'ask_later',
                reject_count INTEGER NOT NULL DEFAULT 1,
                permanently_excluded INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_feedback_lookup
            ON recommendation_feedback (media_type, LOWER(TRIM(title)), release_year)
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


def compute_taste_fingerprint(
    history: list[TitleRecord],
    settings: TasteSettings,
) -> str:
    signal_parts: list[str] = [
        f"countries={','.join(settings.excluded_countries)}",
        f"langs={','.join(settings.excluded_languages)}",
        f"notes={settings.excluded_notes.strip()}",
    ]
    for item in history:
        if (
            item.rating is not None
            or item.status in ("liked", "disliked")
            or bool(item.review_text.strip())
        ):
            signal_parts.append(
                f"{item.id}:{item.media_type}:{item.title.strip().lower()}:"
                f"{item.status}:{item.rating}:{hashlib.sha256(item.review_text.encode('utf-8')).hexdigest()[:10]}"
            )
    payload = "\n".join(signal_parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def load_cached_taste_summary() -> tuple[str, str]:
    """Returns (summary_text, fingerprint) from settings."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT key, value FROM settings WHERE key IN ('cached_taste_summary', 'taste_summary_fingerprint')"
        ).fetchall()

    summary = ""
    fingerprint = ""
    for key_raw, val_raw in rows:
        try:
            parsed = json.loads(str(val_raw))
        except json.JSONDecodeError:
            continue
        if str(key_raw) == "cached_taste_summary" and isinstance(parsed, str):
            summary = parsed
        elif str(key_raw) == "taste_summary_fingerprint" and isinstance(parsed, str):
            fingerprint = parsed
    return summary, fingerprint


def save_cached_taste_summary(summary: str, fingerprint: str) -> None:
    """Persists the synthesized taste profile and its library fingerprint in settings."""
    with get_conn() as conn:
        for key, val in (
            ("cached_taste_summary", json.dumps(summary.strip())),
            ("taste_summary_fingerprint", json.dumps(fingerprint.strip())),
        ):
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, val),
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


def _upsert_title_in_conn(conn: sqlite3.Connection, record: TitleRecord) -> bool:
    clean_title = strip_season_suffix(record.title, record.media_type)
    if not clean_title:
        return False

    norm_rating = normalize_rating(record.rating)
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
                tmdb_rating = COALESCE(?, tmdb_rating),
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
                norm_rating,
                record.tmdb_rating,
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
        return True

    conn.execute(
        """
        INSERT INTO titles (
            imdb_id, tmdb_id, media_type, title, release_year, rating, tmdb_rating,
            notes, review_text, status, is_wildcard, reason
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record.imdb_id,
            record.tmdb_id,
            record.media_type,
            clean_title,
            record.release_year,
            norm_rating,
            record.tmdb_rating,
            record.notes,
            record.review_text,
            record.status,
            1 if record.is_wildcard else 0,
            record.reason,
        ),
    )
    return True


def upsert_title(record: TitleRecord) -> None:
    with get_conn() as conn:
        _upsert_title_in_conn(conn, record)


def update_title_user_evaluation(
    title_id: int,
    rating: float | None,
    status: TitleStatus,
    notes: str,
    review_text: str,
) -> None:
    """Explicitly saves user grading, status, notes, and review text on an existing title."""
    norm_rating = normalize_rating(rating)
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE titles SET
                rating = ?,
                status = ?,
                notes = ?,
                review_text = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (norm_rating, status, notes.strip(), review_text.strip(), title_id),
        )


def upsert_titles_batch(
    records: list[TitleRecord],
    on_progress: Callable[[int, int, str], None] | None = None,
    chunk_size: int = 250,
) -> int:
    total = len(records)
    if total == 0:
        return 0

    written = 0
    step = max(1, chunk_size)

    with get_conn() as conn:
        existing_rows = conn.execute(
            "SELECT id, imdb_id, media_type, LOWER(TRIM(title)), release_year FROM titles ORDER BY id ASC"
        ).fetchall()

        by_imdb: dict[str, int] = {}
        by_type_title_year: dict[tuple[str, str, int | None], int] = {}
        by_type_title_any_year: dict[tuple[str, str], int] = {}

        for r_id, r_imdb, r_mtype, r_norm_title, r_year in existing_rows:
            if not isinstance(r_id, (int, float)):
                continue
            row_id = int(r_id)
            norm_title = str(r_norm_title or "")
            mtype = str(r_mtype or "")
            year_val = int(r_year) if isinstance(r_year, (int, float)) else None

            if isinstance(r_imdb, str) and r_imdb.strip():
                by_imdb.setdefault(r_imdb.strip(), row_id)
            by_type_title_year.setdefault((mtype, norm_title, year_val), row_id)
            if (
                mtype,
                norm_title,
            ) not in by_type_title_any_year or year_val is not None:
                by_type_title_any_year[(mtype, norm_title)] = row_id

        for idx, record in enumerate(records, start=1):
            clean_title = strip_season_suffix(record.title, record.media_type)
            if not clean_title:
                continue

            norm_rating = normalize_rating(record.rating)
            raw_norm = record.title.strip().lower()
            clean_norm = clean_title.strip().lower()

            matched_id: int | None = None
            if record.imdb_id and record.imdb_id.strip() in by_imdb:
                matched_id = by_imdb[record.imdb_id.strip()]
            elif record.release_year is not None:
                for candidate_title in (raw_norm, clean_norm):
                    hit = by_type_title_year.get(
                        (record.media_type, candidate_title, record.release_year)
                    )
                    if hit is not None:
                        matched_id = hit
                        break
            if matched_id is None:
                for candidate_title in (raw_norm, clean_norm):
                    hit = by_type_title_any_year.get(
                        (record.media_type, candidate_title)
                    )
                    if hit is not None:
                        matched_id = hit
                        break

            if matched_id is not None:
                conn.execute(
                    """
                    UPDATE titles SET
                        imdb_id = COALESCE(imdb_id, ?),
                        tmdb_id = COALESCE(tmdb_id, ?),
                        title = CASE WHEN release_year IS NULL AND ? IS NOT NULL THEN ? ELSE title END,
                        release_year = COALESCE(release_year, ?),
                        rating = COALESCE(rating, ?),
                        tmdb_rating = COALESCE(?, tmdb_rating),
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
                        norm_rating,
                        record.tmdb_rating,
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
                        matched_id,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO titles (
                        imdb_id, tmdb_id, media_type, title, release_year, rating, tmdb_rating,
                        notes, review_text, status, is_wildcard, reason
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.imdb_id,
                        record.tmdb_id,
                        record.media_type,
                        clean_title,
                        record.release_year,
                        norm_rating,
                        record.tmdb_rating,
                        record.notes,
                        record.review_text,
                        record.status,
                        1 if record.is_wildcard else 0,
                        record.reason,
                    ),
                )
                new_id = int(cur.lastrowid or 0)
                if new_id:
                    if record.imdb_id and record.imdb_id.strip():
                        by_imdb.setdefault(record.imdb_id.strip(), new_id)
                    by_type_title_year.setdefault(
                        (record.media_type, clean_norm, record.release_year), new_id
                    )
                    by_type_title_any_year.setdefault(
                        (record.media_type, clean_norm), new_id
                    )

            written += 1
            if idx % step == 0 or idx == total:
                conn.commit()
                if on_progress is not None:
                    on_progress(idx, total, clean_title)

    return written


def merge_title_records(
    target_id: int,
    source_id: int,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """Merges source_id into target_id while preserving user ratings/reviews/notes and TMDB IDs."""
    if target_id == source_id:
        return False

    def _run(active_conn: sqlite3.Connection) -> bool:
        t_row = active_conn.execute(
            """
            SELECT id, imdb_id, tmdb_id, media_type, title, release_year,
                   rating, tmdb_rating, notes, review_text, status, is_wildcard, reason
            FROM titles WHERE id = ?
            """,
            (target_id,),
        ).fetchone()
        s_row = active_conn.execute(
            """
            SELECT id, imdb_id, tmdb_id, media_type, title, release_year,
                   rating, tmdb_rating, notes, review_text, status, is_wildcard, reason
            FROM titles WHERE id = ?
            """,
            (source_id,),
        ).fetchone()

        if t_row is None or s_row is None:
            return False

        imdb_id = t_row[1] or s_row[1]
        tmdb_id = t_row[2] if t_row[2] is not None else s_row[2]
        media_type = normalize_media_type(t_row[3])
        title = str(t_row[4] or s_row[4] or "").strip()
        release_year = t_row[5] if t_row[5] is not None else s_row[5]
        rating = t_row[6] if t_row[6] is not None else s_row[6]
        tmdb_rating = t_row[7] if t_row[7] is not None else s_row[7]

        notes_parts = [
            p.strip() for p in (str(t_row[8] or ""), str(s_row[8] or "")) if p.strip()
        ]
        merged_notes = " | ".join(dict.fromkeys(notes_parts))

        rev_parts = [
            p.strip() for p in (str(t_row[9] or ""), str(s_row[9] or "")) if p.strip()
        ]
        merged_reviews = "\n---\n".join(dict.fromkeys(rev_parts))

        statuses = {
            normalize_status(t_row[10]),
            normalize_status(s_row[10]),
        }
        if "liked" in statuses:
            final_status: TitleStatus = "liked"
        elif "disliked" in statuses:
            final_status = "disliked"
        elif "watched" in statuses:
            final_status = "watched"
        else:
            final_status = "recommended"

        wildcard_val = 1 if (bool(t_row[11]) or bool(s_row[11])) else 0
        reason_val = str(t_row[12] or s_row[12] or "").strip()

        active_conn.execute("DELETE FROM titles WHERE id = ?", (source_id,))
        active_conn.execute(
            """
            UPDATE titles SET
                imdb_id = ?,
                tmdb_id = ?,
                media_type = ?,
                title = ?,
                release_year = ?,
                rating = ?,
                tmdb_rating = ?,
                notes = ?,
                review_text = ?,
                status = ?,
                is_wildcard = ?,
                reason = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                imdb_id,
                tmdb_id,
                media_type,
                title,
                release_year,
                rating,
                tmdb_rating,
                merged_notes,
                merged_reviews,
                final_status,
                wildcard_val,
                reason_val,
                target_id,
            ),
        )
        return True

    if conn is not None:
        return _run(conn)

    with get_conn() as owned_conn:
        return _run(owned_conn)


def save_canonical_record(record: TitleRecord) -> tuple[TitleRecord, int]:
    """
    Applies a TMDB-verified record (overwriting title, media_type, release_year, IDs, tmdb_rating
    while keeping user rating, status, notes, and reviews) and auto-merges any duplicate rows.
    Returns (saved_record, merged_duplicate_count).
    """
    clean_title = (
        strip_season_suffix(record.title, record.media_type).strip()
        or record.title.strip()
    )
    norm_rating = normalize_rating(record.rating)
    merged_count = 0

    with get_conn() as conn:
        target_id: int | None = int(record.id) if record.id is not None else None
        candidate_ids: list[int] = []

        if target_id is not None:
            exists = conn.execute(
                "SELECT id FROM titles WHERE id = ?", (target_id,)
            ).fetchone()
            if exists is None:
                target_id = None

        if record.tmdb_id is not None:
            for r in conn.execute(
                "SELECT id FROM titles WHERE media_type = ? AND tmdb_id = ? ORDER BY id ASC",
                (record.media_type, record.tmdb_id),
            ).fetchall():
                if isinstance(r[0], (int, float)):
                    rid = int(r[0])
                    if rid not in candidate_ids:
                        candidate_ids.append(rid)

        if record.release_year is not None:
            for r in conn.execute(
                """
                SELECT id FROM titles
                WHERE media_type = ?
                  AND LOWER(TRIM(title)) = LOWER(TRIM(?))
                  AND release_year = ?
                ORDER BY id ASC
                """,
                (record.media_type, clean_title, record.release_year),
            ).fetchall():
                if isinstance(r[0], (int, float)):
                    rid = int(r[0])
                    if rid not in candidate_ids:
                        candidate_ids.append(rid)

        if target_id is None and candidate_ids:
            target_id = candidate_ids[0]

        duplicate_ids = [rid for rid in candidate_ids if rid != target_id]

    for dup_id in duplicate_ids:
        if target_id and merge_title_records(target_id, dup_id):
            merged_count += 1

    with get_conn() as conn:
        if target_id is None:
            cur = conn.execute(
                """
                INSERT INTO titles (
                    imdb_id, tmdb_id, media_type, title, release_year, rating, tmdb_rating,
                    notes, review_text, status, is_wildcard, reason
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.imdb_id,
                    record.tmdb_id,
                    record.media_type,
                    clean_title,
                    record.release_year,
                    norm_rating,
                    record.tmdb_rating,
                    record.notes,
                    record.review_text,
                    record.status,
                    1 if record.is_wildcard else 0,
                    record.reason,
                ),
            )
            target_id = int(cur.lastrowid or 0)
        else:
            conn.execute(
                """
                UPDATE titles SET
                    imdb_id = COALESCE(?, imdb_id),
                    tmdb_id = COALESCE(?, tmdb_id),
                    media_type = ?,
                    title = ?,
                    release_year = ?,
                    rating = COALESCE(rating, ?),
                    tmdb_rating = COALESCE(?, tmdb_rating),
                    notes = CASE WHEN notes = '' AND ? != '' THEN ? ELSE notes END,
                    review_text = CASE WHEN review_text = '' AND ? != '' THEN ? ELSE review_text END,
                    status = ?,
                    is_wildcard = CASE WHEN is_wildcard = 1 THEN 1 ELSE ? END,
                    reason = CASE WHEN reason = '' AND ? != '' THEN ? ELSE reason END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    record.imdb_id,
                    record.tmdb_id,
                    record.media_type,
                    clean_title,
                    record.release_year,
                    norm_rating,
                    record.tmdb_rating,
                    record.notes,
                    record.notes,
                    record.review_text,
                    record.review_text,
                    record.status,
                    1 if record.is_wildcard else 0,
                    record.reason,
                    record.reason,
                    target_id,
                ),
            )

    saved = TitleRecord(
        id=target_id,
        title=clean_title,
        media_type=record.media_type,
        release_year=record.release_year,
        rating=norm_rating,
        tmdb_rating=record.tmdb_rating,
        notes=record.notes,
        review_text=record.review_text,
        status=record.status,
        is_wildcard=record.is_wildcard,
        reason=record.reason,
        imdb_id=record.imdb_id,
        tmdb_id=record.tmdb_id,
    )
    return saved, merged_count


def list_titles(statuses: list[TitleStatus] | None = None) -> list[TitleRecord]:
    query = (
        "SELECT id, imdb_id, tmdb_id, media_type, title, release_year, rating, tmdb_rating, "
        "notes, review_text, status, is_wildcard, reason FROM titles"
    )
    params: list[str] = []
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        query += f" WHERE status IN ({placeholders})"
        params.extend(statuses)
    query += " ORDER BY COALESCE(rating, tmdb_rating, 0) DESC, id DESC"

    with get_conn() as conn:
        rows: list[tuple[object, ...]] = conn.execute(query, params).fetchall()

    records: list[TitleRecord] = []
    for r in rows:
        row_id = int(r[0]) if isinstance(r[0], (int, float)) else None
        imdb_id = str(r[1]).strip() if r[1] else None
        tmdb_id = int(r[2]) if isinstance(r[2], (int, float)) else None
        media_type = normalize_media_type(r[3])
        title = str(r[4] or "")
        release_year = int(r[5]) if isinstance(r[5], (int, float)) else None
        rating = float(r[6]) if isinstance(r[6], (int, float)) else None
        tmdb_rating = float(r[7]) if isinstance(r[7], (int, float)) else None
        notes = str(r[8] or "")
        review_text = str(r[9] or "")
        status = normalize_status(r[10])
        is_wildcard = bool(r[11])
        reason = str(r[12] or "")

        records.append(
            TitleRecord(
                id=row_id,
                imdb_id=imdb_id,
                tmdb_id=tmdb_id,
                media_type=media_type,
                title=title,
                release_year=release_year,
                rating=rating,
                tmdb_rating=tmdb_rating,
                notes=notes,
                review_text=review_text,
                status=status,
                is_wildcard=is_wildcard,
                reason=reason,
            )
        )
    return records


def record_recommendation_feedback(
    title: str,
    media_type: str,
    release_year: int | None,
    tmdb_id: int | None,
    action: FeedbackAction,
    max_rejections: int = 3,
) -> RecommendationFeedback:
    clean_title = title.strip()
    mtype = normalize_media_type(media_type)

    with get_conn() as conn:
        if action == "accepted":
            existing = conn.execute(
                """
                SELECT id, reject_count FROM recommendation_feedback
                WHERE media_type = ? AND LOWER(TRIM(title)) = LOWER(TRIM(?))
                LIMIT 1
                """,
                (mtype, clean_title),
            ).fetchone()
            if existing is not None and isinstance(existing[0], (int, float)):
                row_id = int(existing[0])
                prev_cnt = (
                    int(existing[1]) if isinstance(existing[1], (int, float)) else 0
                )
                conn.execute(
                    """
                    UPDATE recommendation_feedback
                    SET last_action = 'accepted',
                        permanently_excluded = 0,
                        tmdb_id = COALESCE(?, tmdb_id),
                        release_year = COALESCE(?, release_year),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (tmdb_id, release_year, row_id),
                )
                return RecommendationFeedback(
                    id=row_id,
                    title=clean_title,
                    media_type=mtype,
                    release_year=release_year,
                    tmdb_id=tmdb_id,
                    action="accepted",
                    reject_count=prev_cnt,
                    permanently_excluded=False,
                )
            cur = conn.execute(
                """
                INSERT INTO recommendation_feedback (
                    tmdb_id, media_type, title, release_year,
                    last_action, reject_count, permanently_excluded
                )
                VALUES (?, ?, ?, ?, 'accepted', 0, 0)
                """,
                (tmdb_id, mtype, clean_title, release_year),
            )
            return RecommendationFeedback(
                id=int(cur.lastrowid or 0),
                title=clean_title,
                media_type=mtype,
                release_year=release_year,
                tmdb_id=tmdb_id,
                action="accepted",
                reject_count=0,
                permanently_excluded=False,
            )

        row = conn.execute(
            """
            SELECT id, reject_count, permanently_excluded
            FROM recommendation_feedback
            WHERE media_type = ? AND LOWER(TRIM(title)) = LOWER(TRIM(?))
            ORDER BY id ASC LIMIT 1
            """,
            (mtype, clean_title),
        ).fetchone()

        if row is not None and isinstance(row[0], (int, float)):
            row_id = int(row[0])
            prev_count = int(row[1]) if isinstance(row[1], (int, float)) else 0
            next_count = prev_count + 1
            is_perm = 1 if next_count >= max_rejections else 0
            conn.execute(
                """
                UPDATE recommendation_feedback
                SET last_action = ?,
                    reject_count = ?,
                    permanently_excluded = ?,
                    tmdb_id = COALESCE(?, tmdb_id),
                    release_year = COALESCE(?, release_year),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (action, next_count, is_perm, tmdb_id, release_year, row_id),
            )
            return RecommendationFeedback(
                id=row_id,
                title=clean_title,
                media_type=mtype,
                release_year=release_year,
                tmdb_id=tmdb_id,
                action=action,
                reject_count=next_count,
                permanently_excluded=bool(is_perm),
            )

        is_perm_init = 1 if 1 >= max_rejections else 0
        cur = conn.execute(
            """
            INSERT INTO recommendation_feedback (
                tmdb_id, media_type, title, release_year,
                last_action, reject_count, permanently_excluded
            )
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (tmdb_id, mtype, clean_title, release_year, action, is_perm_init),
        )
        return RecommendationFeedback(
            id=int(cur.lastrowid or 0),
            title=clean_title,
            media_type=mtype,
            release_year=release_year,
            tmdb_id=tmdb_id,
            action=action,
            reject_count=1,
            permanently_excluded=bool(is_perm_init),
        )


def list_recommendation_feedback() -> list[RecommendationFeedback]:
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT id, tmdb_id, media_type, title, release_year,
                   last_action, reject_count, permanently_excluded, COALESCE(updated_at, '')
            FROM recommendation_feedback
            ORDER BY updated_at DESC, id DESC
            """).fetchall()

    results: list[RecommendationFeedback] = []
    for r in rows:
        row_id = int(r[0]) if isinstance(r[0], (int, float)) else None
        tmdb_id = int(r[1]) if isinstance(r[1], (int, float)) else None
        mtype = normalize_media_type(r[2])
        title = str(r[3] or "")
        year = int(r[4]) if isinstance(r[4], (int, float)) else None
        raw_act = str(r[5] or "ask_later").strip().lower()
        action: FeedbackAction = (
            "not_for_me"
            if raw_act == "not_for_me"
            else ("accepted" if raw_act == "accepted" else "ask_later")
        )
        rej_cnt = int(r[6]) if isinstance(r[6], (int, float)) else 0
        perm_excl = bool(r[7])
        upd = str(r[8] or "")
        results.append(
            RecommendationFeedback(
                id=row_id,
                title=title,
                media_type=mtype,
                release_year=year,
                tmdb_id=tmdb_id,
                action=action,
                reject_count=rej_cnt,
                permanently_excluded=perm_excl,
                updated_at=upd,
            )
        )
    return results


def delete_title_by_id(title_id: int) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM titles WHERE id = ?", (title_id,))


def clear_all_titles() -> int:
    with get_conn() as conn:
        cursor = conn.execute("DELETE FROM titles")
        return cursor.rowcount
