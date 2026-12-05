from collections.abc import Callable
import re
from typing import cast
from models import MediaType, TitleStatus


def normalize_media_type(value: object) -> MediaType:
    return "tv" if str(value or "").strip().lower() == "tv" else "movie"


def normalize_status(value: object) -> TitleStatus:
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


def _is_removable_bonus_or_trailer(title: str) -> bool:
    cleaned = title.strip()
    if not cleaned:
        return False
    return bool(
        re.search(
            r"\[bonus\]|\b(?:official\s+trailer|season\s+\d+\s+trailer|trailer)\b|^episode\s+(?:0|101)\b",
            cleaned,
            re.IGNORECASE,
        )
    )


def purge_bonus_and_trailer_rows(
    on_progress: Callable[[int, int, str], None] | None = None,
) -> int:
    """
    Removes unmatched trailer, [Bonus], and Episode 0 / Episode 101 rows.
    Returns the number of deleted rows.
    """
    from db import get_conn

    deleted = 0
    with get_conn() as conn:
        candidates = conn.execute(
            "SELECT id, title FROM titles WHERE tmdb_id IS NULL ORDER BY id ASC"
        ).fetchall()
        total = max(1, len(candidates))
        for idx, (r_id, r_title) in enumerate(candidates, start=1):
            if on_progress is not None:
                on_progress(
                    idx,
                    total,
                    f"Checking bonus/trailer rows ({idx}/{total}): {r_title}",
                )
            if isinstance(r_id, (int, float)) and _is_removable_bonus_or_trailer(
                str(r_title or "")
            ):
                conn.execute("DELETE FROM titles WHERE id = ?", (int(r_id),))
                deleted += 1
    return deleted


def extract_episode_series_title(
    title: str,
    known_tv_titles: set[str] | None = None,
) -> str | None:
    """
    Returns a cleaned base series title if `title` looks like a series episode entry,
    or None if it is not an episode pattern.
    """
    cleaned = title.strip()
    if not cleaned:
        return None

    if _is_removable_bonus_or_trailer(cleaned):
        return ""

    has_ep_paren = bool(
        re.search(r"\(\s*(?:episode|ep\.?)\s*\d+\s*\)\s*$", cleaned, re.I)
    )
    has_ep_prefix = bool(re.match(r"^(?:episode|ep\.?)\s*#?\d+\b", cleaned, re.I))
    if not (has_ep_paren or has_ep_prefix):
        return None

    cleaned = re.sub(
        r"\s*\(\s*(?:episode|ep\.?)\s*\d+\s*\)\s*$", "", cleaned, flags=re.I
    ).strip()

    if cleaned.startswith(":"):
        return ""

    parts = [p.strip() for p in cleaned.split(":") if p.strip()]
    if len(parts) >= 2:
        if len(parts) >= 3 and parts[0].lower() == "anthracite":
            return "Anthracite"

        if known_tv_titles:
            for k in range(min(3, len(parts)), 0, -1):
                prefix_cand = ": ".join(parts[:k]).strip(" -–—:;,")
                if prefix_cand.lower() in known_tv_titles:
                    return prefix_cand

        kept: list[str] = [parts[0]]
        for seg in parts[1:]:
            if re.match(
                r"^(?:season|series|part|volume|vol\.?|book|chapter|episode|ep\.?|limited\s+series|special|collection|first\s+cup|\d+)\b",
                seg,
                re.I,
            ):
                break
            kept.append(seg)
        cleaned = ": ".join(kept).strip(" -–—:;,")

    return strip_season_suffix(cleaned, "tv").strip(" -–—:;,")


def _extract_parent_tv_title(
    title: str,
    known_tv_titles: set[str],
) -> str | None:
    cleaned = title.strip()
    if not cleaned:
        return None

    if _is_removable_bonus_or_trailer(cleaned):
        return ""

    if re.match(r"^(?:episode|ep\.?)\s*#?\d+\s*:", cleaned, re.I):
        return ""

    parts = [p.strip() for p in cleaned.split(":") if p.strip()]
    if len(parts) < 2:
        return None

    if len(parts) >= 3 and parts[0].lower() == "anthracite":
        return "Anthracite"

    for k in range(min(3, len(parts) - 1), 0, -1):
        prefix_cand = ": ".join(parts[:k]).strip(" -–—:;,")
        if prefix_cand and prefix_cand.lower() in known_tv_titles:
            if prefix_cand.lower() != cleaned.lower():
                return prefix_cand

    if len(parts) >= 3:
        has_episode_marker = any(
            re.match(
                r"^(?:season|series|part|volume|vol\.?|book|chapter|episode|ep\.?|limited\s+series|special|collection|first\s+cup|\d+)\b",
                seg,
                re.I,
            )
            for seg in parts[1:]
        )
        if has_episode_marker:
            base = parts[0].strip(" -–—:;,")
            return strip_season_suffix(base, "tv")

    return None


def consolidate_tv_series(
    on_progress: Callable[[int, int, str], None] | None = None,
) -> int:
    from db import get_conn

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

        total_groups = max(1, len(groups))
        for g_idx, (group_key, group_rows) in enumerate(groups.items(), start=1):
            if on_progress is not None:
                on_progress(
                    g_idx,
                    total_groups,
                    f"Checking TV series ({g_idx}/{total_groups}): {group_key}",
                )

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

            group_ids = {
                int(r[0]) for r in group_rows if isinstance(r[0], (int, float))
            }
            if best_year is not None:
                colliding = conn.execute(
                    """
                    SELECT id, imdb_id, tmdb_id, rating, notes, review_text, status
                    FROM titles
                    WHERE media_type = 'tv'
                      AND id != ?
                      AND LOWER(TRIM(title)) = LOWER(TRIM(?))
                      AND release_year = ?
                    """,
                    (primary_id, clean_series_title, best_year),
                ).fetchall()
                for c_row in colliding:
                    if not isinstance(c_row[0], (int, float)):
                        continue
                    c_id = int(c_row[0])
                    if c_row[1] and str(c_row[1]).strip() not in imdb_ids:
                        imdb_ids.append(str(c_row[1]).strip())
                    if (
                        isinstance(c_row[2], (int, float))
                        and int(c_row[2]) not in tmdb_ids
                    ):
                        tmdb_ids.append(int(c_row[2]))
                    if isinstance(c_row[3], (int, float)):
                        best_rating = (
                            max(best_rating, float(c_row[3]))
                            if best_rating is not None
                            else float(c_row[3])
                        )
                    if (
                        str(c_row[4] or "").strip()
                        and str(c_row[4]).strip() not in notes_list
                    ):
                        notes_list.append(str(c_row[4]).strip())
                    if (
                        str(c_row[5] or "").strip()
                        and str(c_row[5]).strip() not in reviews_list
                    ):
                        reviews_list.append(str(c_row[5]).strip())
                    c_status = str(c_row[6] or "watched").lower()
                    if c_status == "liked" or (
                        c_status == "disliked" and final_status != "liked"
                    ):
                        final_status = c_status
                    conn.execute("DELETE FROM titles WHERE id = ?", (c_id,))
                    if c_id not in group_ids:
                        merged_count += 1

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


def collapse_episode_rows(
    on_progress: Callable[[int, int, str], None] | None = None,
) -> tuple[int, int]:
    """
    Purges unmatched bonus/trailer/Episode 0/101 rows, scans remaining titles for episode
    entries and multi-segment TV episode titles, and merges them into their parent series
    across two passes using a fresh DB snapshot per pass.
    Returns (merged_or_removed_count, series_groups_touched).
    """
    from db import get_conn, merge_title_records

    affected = purge_bonus_and_trailer_rows(on_progress=on_progress)
    groups_touched = 0

    with get_conn() as conn:
        for pass_num in (1, 2):
            all_rows: list[tuple[object, ...]] = conn.execute(
                "SELECT id, media_type, title, release_year, rating FROM titles ORDER BY id ASC"
            ).fetchall()

            title_by_id: dict[int, str] = {}
            tv_by_name: dict[str, int] = {}
            for r_id, r_mtype, r_title, _, _ in all_rows:
                if not isinstance(r_id, (int, float)):
                    continue
                row_id = int(r_id)
                title_str = str(r_title or "")
                title_by_id[row_id] = title_str
                if str(r_mtype) == "tv":
                    norm = title_str.strip().lower()
                    if norm and norm not in tv_by_name:
                        tv_by_name[norm] = row_id

            known_tv = set(tv_by_name.keys())
            episode_groups: dict[str, list[int]] = {}
            headless_ids: list[int] = []

            for r_id, r_mtype, r_title, _, _ in all_rows:
                if not isinstance(r_id, (int, float)):
                    continue
                row_id = int(r_id)
                raw_t = str(r_title or "")
                base_series = extract_episode_series_title(
                    raw_t, known_tv_titles=known_tv
                )
                if base_series is None and str(r_mtype) == "tv":
                    base_series = _extract_parent_tv_title(
                        raw_t, known_tv_titles=known_tv
                    )

                if base_series is None:
                    continue
                if base_series == "":
                    headless_ids.append(row_id)
                else:
                    episode_groups.setdefault(base_series.lower(), []).append(row_id)

            for h_id in headless_ids:
                cur = conn.execute("DELETE FROM titles WHERE id = ?", (h_id,))
                if cur.rowcount > 0:
                    affected += cur.rowcount

            items = list(episode_groups.items())
            total = max(1, len(items))
            for idx, (series_key, ep_ids) in enumerate(items, start=1):
                if on_progress is not None:
                    on_progress(
                        idx,
                        total,
                        f"Pass {pass_num}/2 — Collapsing episodes ({idx}/{total}): {series_key}",
                    )

                target_id = tv_by_name.get(series_key)
                if target_id is not None:
                    for ep_id in ep_ids:
                        if ep_id != target_id and merge_title_records(
                            target_id, ep_id, conn=conn
                        ):
                            affected += 1
                    groups_touched += 1
                elif len(ep_ids) >= 1:
                    target_id = ep_ids[0]
                    raw_target_title = title_by_id.get(target_id, "")
                    proper_name = (
                        extract_episode_series_title(
                            raw_target_title, known_tv_titles=known_tv
                        )
                        or _extract_parent_tv_title(
                            raw_target_title, known_tv_titles=known_tv
                        )
                        or series_key.title()
                    )
                    conn.execute(
                        "UPDATE titles SET media_type = 'tv', title = ?, release_year = NULL WHERE id = ?",
                        (proper_name, target_id),
                    )
                    title_by_id[target_id] = proper_name
                    tv_by_name[series_key] = target_id
                    known_tv.add(series_key)
                    for ep_id in ep_ids[1:]:
                        if merge_title_records(target_id, ep_id, conn=conn):
                            affected += 1
                    groups_touched += 1

    return affected, groups_touched


def reconcile_netflix_rating_types(
    on_progress: Callable[[int, int, str], None] | None = None,
) -> int:
    """
    Merges Netflix rating rows imported as 'movie' into matching 'tv' rows
    when the same title exists as 'tv' and not as a distinct non-rating movie.
    Returns the number of merged duplicate rows.
    """
    from db import get_conn, merge_title_records

    merged = 0
    with get_conn() as conn:
        tv_rows = conn.execute(
            "SELECT id, LOWER(TRIM(title)) FROM titles WHERE media_type = 'tv' ORDER BY id ASC"
        ).fetchall()
        tv_by_title: dict[str, int] = {}
        for r_id, norm_title in tv_rows:
            if isinstance(r_id, (int, float)) and norm_title:
                tv_by_title.setdefault(str(norm_title), int(r_id))

        movie_rows = conn.execute("""
            SELECT id, LOWER(TRIM(title))
            FROM titles
            WHERE media_type = 'movie'
              AND notes LIKE '%Netflix ratings%'
            ORDER BY id ASC
            """).fetchall()

        total = max(1, len(movie_rows))
        for idx, (m_id, norm_title) in enumerate(movie_rows, start=1):
            if on_progress is not None:
                on_progress(
                    idx,
                    total,
                    f"Reconciling Netflix rating types ({idx}/{total}): {norm_title}",
                )
            if not isinstance(m_id, (int, float)) or not norm_title:
                continue
            key = str(norm_title)
            tv_id = tv_by_title.get(key)
            if tv_id is None:
                continue

            other_movie = conn.execute(
                """
                SELECT id FROM titles
                WHERE media_type = 'movie'
                  AND LOWER(TRIM(title)) = ?
                  AND id != ?
                  AND notes NOT LIKE '%Netflix ratings%'
                LIMIT 1
                """,
                (key, int(m_id)),
            ).fetchone()
            if other_movie is not None:
                continue

            if merge_title_records(tv_id, int(m_id), conn=conn):
                merged += 1

    return merged


def run_full_cleanup(
    on_progress: Callable[[int, int, str], None] | None = None,
    max_passes: int = 4,
) -> dict[str, int]:
    """
    Runs episode collapsing and Netflix rating media-type reconciliation until
    no further rows are merged or removed (up to `max_passes`).
    """
    totals = {
        "passes": 0,
        "seasons_consolidated": 0,
        "episodes_collapsed": 0,
        "ratings_reconciled": 0,
    }

    for pass_idx in range(1, max_passes + 1):
        totals["passes"] = pass_idx
        if on_progress is not None:
            on_progress(
                pass_idx, max_passes, f"Cleanup pass {pass_idx}/{max_passes}..."
            )

        sea_changed = consolidate_tv_series(on_progress=on_progress)
        ep_changed, _ = collapse_episode_rows(on_progress=on_progress)
        rec_changed = reconcile_netflix_rating_types(on_progress=on_progress)

        totals["seasons_consolidated"] += sea_changed
        totals["episodes_collapsed"] += ep_changed
        totals["ratings_reconciled"] += rec_changed

        if sea_changed == 0 and ep_changed == 0 and rec_changed == 0:
            break

    return totals
