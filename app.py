from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv
import streamlit as st
import hmac

load_dotenv()

from config import BASE_DIR, NETFLIX_PROFILE
from db import (
    delete_title_by_id,
    init_db,
    list_recommendation_feedback,
    list_titles,
    load_settings,
    compute_taste_fingerprint,
    load_cached_taste_summary,
    save_cached_taste_summary,
    record_recommendation_feedback,
    save_canonical_record,
    save_settings,
    update_title_user_evaluation,
    upsert_title,
)
from importers import (
    import_imdb_ratings_csv,
    import_netflix_ratings_csv,
    import_netflix_viewing_csv,
    import_reviews_json,
)
from library_cleanup import run_full_cleanup, normalize_media_type
from models import (
    RATING_MAX,
    RATING_MIN,
    RATING_STEP,
    EnrichedRecommendation,
    MediaType,
    RecommendationFeedback,
    TasteSettings,
    TitleRecord,
    TitleStatus,
    TmdbCandidate,
    FeedbackAction,
    normalize_rating,
)
from recommender import generate_recommendations
from tmdb import (
    InspectedTitleDetails,
    UnmatchedTitleEntry,
    backfill_missing_ids,
    enrich_recommendations_parallel,
    fetch_title_inspection_details,
    resolve_candidate_record,
    search_candidates,
)
from ui_helpers import handle_empty_library, parse_csv_tokens, run_batch_import
from mailer import sign_email_action

st.set_page_config(page_title="MironWatch — Personal Taste Engine", layout="wide")
init_db()


def _process_email_query_action() -> None:
    qp = st.query_params
    action = str(qp.get("mw_action") or "").strip().lower()
    if not action:
        return

    raw_mtype = str(qp.get("media_type") or "movie").strip().lower()
    media_type: MediaType = normalize_media_type(raw_mtype)
    title = str(qp.get("title") or "").strip()
    sig = str(qp.get("sig") or "").strip()
    tmdb_raw = str(qp.get("tmdb_id") or "").strip()
    tmdb_id = int(tmdb_raw) if tmdb_raw.isdigit() else 0
    year_raw = str(qp.get("year") or "").strip()
    release_year = int(year_raw) if year_raw.isdigit() else None
    rt_raw = str(qp.get("tmdb_rating") or "").strip()
    try:
        tmdb_rating: float | None = float(rt_raw) if rt_raw else None
    except ValueError:
        tmdb_rating = None
    is_wildcard = str(qp.get("wildcard") or "0").strip() == "1"

    expected_sig = sign_email_action(action, media_type, tmdb_id, title)
    st.query_params.clear()

    if not title or not sig or not hmac.compare_digest(sig, expected_sig):
        st.session_state["email_action_banner"] = (
            "warning",
            "Ignored invalid or unsigned email action link.",
        )
        return

    if action == "open":
        upsert_title(
            TitleRecord(
                title=title,
                media_type=media_type,
                release_year=release_year,
                tmdb_rating=tmdb_rating,
                status="recommended",
                is_wildcard=is_wildcard,
                tmdb_id=tmdb_id or None,
            )
        )
        st.session_state["email_action_banner"] = (
            "info",
            f"Opened '{title}' from digest email—you can inspect or grade it in 'My Library & Inspector'.",
        )
        return

    if action in ("ask_later", "not_for_me"):
        fb_act: FeedbackAction = "not_for_me" if action == "not_for_me" else "ask_later"
        fb = record_recommendation_feedback(
            title=title,
            media_type=media_type,
            release_year=release_year,
            tmdb_id=tmdb_id or None,
            action=fb_act,
        )
        detail = (
            "permanently suppressed (3/3 rejections)."
            if fb.permanently_excluded
            else f"recorded ({fb.reject_count}/3 before permanent exclusion)."
        )
        st.session_state["email_action_banner"] = (
            "success",
            f"Email update: '{title}' marked '{fb_act}' — {detail}",
        )
        return

    score_map: dict[str, tuple[float | None, TitleStatus]] = {
        "watched": (None, "watched"),
        "love": (9.5, "watched"),
        "like": (8.5, "watched"),
        "dislike": (3.0, "disliked"),
    }
    if action in score_map:
        score_val, next_status = score_map[action]
        upsert_title(
            TitleRecord(
                title=title,
                media_type=media_type,
                release_year=release_year,
                rating=score_val,
                tmdb_rating=tmdb_rating,
                status=next_status,
                is_wildcard=is_wildcard,
                tmdb_id=tmdb_id or None,
            )
        )
        record_recommendation_feedback(
            title=title,
            media_type=media_type,
            release_year=release_year,
            tmdb_id=tmdb_id or None,
            action="accepted",
        )
        label_rt = f" ({score_val}/10)" if score_val is not None else " (unrated)"
        st.session_state["email_action_banner"] = (
            "success",
            f"Email update saved: '{title}' → status={next_status}{label_rt}.",
        )


_process_email_query_action()

if "recs" not in st.session_state:
    st.session_state.recs = []  # list[EnrichedRecommendation]
if "taste_summary" not in st.session_state:
    st.session_state.taste_summary = ""
if "unmatched_queue" not in st.session_state:
    st.session_state.unmatched_queue = []  # list[UnmatchedTitleEntry]
if "inspected_details" not in st.session_state:
    st.session_state.inspected_details = None  # InspectedTitleDetails | None
if "inspected_record_id" not in st.session_state:
    st.session_state.inspected_record_id = None  # int | None


def _is_permanently_suppressed(
    title: str,
    media_type: MediaType,
    suppressed_keys: set[tuple[MediaType, str]],
) -> bool:
    return (media_type, title.strip().lower()) in suppressed_keys


st.title("MironWatch — Personal Movie & TV Engine")

banner = st.session_state.pop("email_action_banner", None)
if banner is not None:
    level, text = banner
    if level == "success":
        st.success(text)
        st.caption("Action recorded — closing this tab automatically...")
        st.iframe(
            """
            <script>
              setTimeout(function() { window.close(); }, 1200);
            </script>
            """,
            height=1,
        )
    elif level == "warning":
        st.warning(text)
    else:
        st.info(text)

current_settings: TasteSettings = load_settings()

with st.sidebar:
    st.header("Taste & Guardrail Controls")
    region_options: list[str] = ["IL", "US", "GB", "DE"]
    region_index = (
        region_options.index(current_settings.region)
        if current_settings.region in region_options
        else 0
    )

    surprise_val: int = st.slider(
        "Surprise / Wildcard %",
        min_value=0,
        max_value=100,
        value=current_settings.surprise_pct,
        step=5,
        help="0% = pure core taste matches; higher % reserves slots for controlled experiments.",
    )
    region_val: str = st.selectbox(
        "Streaming Region",
        region_options,
        index=region_index,
    )
    excl_countries_str: str = st.text_input(
        "Excluded Country Codes (ISO-2, comma-separated)",
        value=", ".join(current_settings.excluded_countries),
    )
    excl_langs_str: str = st.text_input(
        "Excluded Language Codes (ISO-639-1, comma-separated)",
        value=", ".join(current_settings.excluded_languages),
    )
    excl_notes_val: str = st.text_area(
        "Hard Guardrail Notes",
        value=current_settings.excluded_notes,
        height=70,
    )

    with st.expander("Edit Saved Taste Profile"):
        saved_summary, _ = load_cached_taste_summary()
        with st.form("edit_taste_summary_form"):
            edited_summary: str = st.text_area(
                "Baseline Taste Summary",
                value=saved_summary or st.session_state.taste_summary,
                height=130,
            )
            if st.form_submit_button("Save Taste Profile"):
                active_fp = compute_taste_fingerprint(list_titles(), current_settings)
                save_cached_taste_summary(edited_summary.strip(), active_fp)
                st.session_state.taste_summary = edited_summary.strip()
                st.success("Saved custom taste profile.")
                st.rerun()

    if st.button("Save Taste Rules"):
        updated_settings = TasteSettings(
            surprise_pct=int(surprise_val),
            region=region_val,
            excluded_countries=parse_csv_tokens(excl_countries_str, uppercase=True),
            excluded_languages=parse_csv_tokens(excl_langs_str, uppercase=False),
            excluded_notes=excl_notes_val.strip(),
        )
        save_settings(updated_settings)
        current_settings = updated_settings
        st.success("Taste rules saved.")

    st.divider()
    st.header("Quick Log")
    with st.form("quick_log", clear_on_submit=True):
        q_title: str = st.text_input("Title")
        q_type: MediaType = (
            "tv" if st.selectbox("Type", ["movie", "tv"]) == "tv" else "movie"
        )
        q_year: int = int(
            st.number_input(
                "Year", min_value=1920, max_value=datetime.now().year, value=2022
            )
        )
        q_has_rating: bool = st.checkbox(
            "Include numeric rating (1.0–10.0)", value=True
        )
        q_rating_val: float = float(
            st.slider(
                "Rating (1.0–10.0, step 0.5)",
                RATING_MIN,
                RATING_MAX,
                8.0,
                RATING_STEP,
            )
        )
        raw_status: str = st.selectbox("Status", ["liked", "watched", "disliked"])
        q_status: TitleStatus = (
            "liked"
            if raw_status == "liked"
            else ("disliked" if raw_status == "disliked" else "watched")
        )
        q_notes: str = st.text_input("Notes / Why")
        q_review: str = st.text_area("Detailed Review (optional)", height=65)

        if st.form_submit_button("Add Entry") and q_title.strip():
            upsert_title(
                TitleRecord(
                    title=q_title.strip(),
                    media_type=q_type,
                    release_year=q_year,
                    rating=normalize_rating(q_rating_val) if q_has_rating else None,
                    notes=q_notes.strip(),
                    review_text=q_review.strip(),
                    status=q_status,
                )
            )
            st.success(f"Saved {q_title.strip()}")

tab_rec, tab_lib, tab_maint = st.tabs(
    ["Recommendations", "My Library & Inspector", "Import & Maintenance"]
)

# ==============================================================================
# TAB 1: RECOMMENDATIONS
# ==============================================================================
with tab_rec:
    mood: str = st.text_input(
        "Session focus or mood (optional)",
        placeholder="e.g., tense espionage drama, limited series",
    )
    c_opt1, c_opt2 = st.columns([1, 2])
    batch_size: int = int(
        c_opt1.number_input("Number of suggestions", min_value=3, max_value=12, value=6)
    )
    force_refresh_taste: bool = c_opt2.checkbox(
        "Force regenerate taste profile",
        value=False,
        help="By default, the cached taste summary is reused until ratings, reviews, or guardrails change.",
    )

    if st.button("Generate Recommendations", type="primary"):
        history: list[TitleRecord] = list_titles()
        feedback_list: list[RecommendationFeedback] = list_recommendation_feedback()
        active_settings: TasteSettings = load_settings()

        current_fp = compute_taste_fingerprint(history, active_settings)
        saved_summary, saved_fp = load_cached_taste_summary()
        use_cached = (
            bool(saved_summary.strip())
            and current_fp == saved_fp
            and not force_refresh_taste
        )

        suppressed_keys: set[tuple[MediaType, str]] = {
            (fb.media_type, fb.title.strip().lower())
            for fb in feedback_list
            if fb.permanently_excluded or fb.reject_count >= 3
        }

        with st.spinner("Analyzing taste, reviews, and enriching candidates..."):
            plan = generate_recommendations(
                history=history,
                settings=active_settings,
                mood_prompt=mood,
                count=batch_size,
                feedback_entries=feedback_list,
                cached_taste_summary=saved_summary if use_cached else "",
                refresh_taste_summary=not use_cached,
            )
            save_cached_taste_summary(plan.taste_summary, current_fp)

            raw_candidates: list[tuple[str, MediaType, int | None, bool, str]] = [
                (
                    rec.title,
                    rec.media_type,
                    rec.release_year,
                    rec.is_wildcard,
                    rec.match_reason,
                )
                for rec in plan.recommendations
                if not _is_permanently_suppressed(
                    rec.title, rec.media_type, suppressed_keys
                )
            ]
            enriched: list[EnrichedRecommendation] = enrich_recommendations_parallel(
                raw_items=raw_candidates,
                settings=active_settings,
                max_workers=4,
            )
            filtered_enriched = [
                item
                for item in enriched
                if not _is_permanently_suppressed(
                    item.title, item.media_type, suppressed_keys
                )
            ]

            st.session_state.taste_summary = plan.taste_summary
            st.session_state.recs = filtered_enriched

    if st.session_state.taste_summary:
        st.info(f"**Taste Profile:** {st.session_state.taste_summary}")

    recs_list: list[EnrichedRecommendation] = st.session_state.recs
    for idx, item in enumerate(recs_list):
        card_key = f"{item.media_type}_{item.tmdb_id}_{idx}"
        c1, c2 = st.columns([1, 4])
        with c1:
            if item.poster_url:
                st.image(item.poster_url, width="stretch")
        with c2:
            tag = "WILDCARD" if item.is_wildcard else "CORE MATCH"
            year_label = str(item.year) if item.year is not None else "N/A"
            genres_label = ", ".join(item.genres) if item.genres else "Uncategorized"
            providers_label = (
                ", ".join(item.streaming)
                if item.streaming
                else f"No flatrate stream listed in {current_settings.region}"
            )

            st.subheader(f"{item.title} ({year_label}) · {tag}")
            st.caption(
                f"{item.media_type.upper()} · TMDB {item.rating:.1f}/10 · {genres_label}"
            )
            st.write(item.overview)
            st.markdown(f"**Why it fits:** {item.match_reason}")
            st.caption(f"Streaming ({current_settings.region}): {providers_label}")

            watched_checked: bool = st.checkbox(
                "Watched",
                value=False,
                key=f"rec_watched_toggle_{card_key}",
            )

            slider_key = f"rec_rating_slider_{card_key}"
            if slider_key not in st.session_state:
                st.session_state[slider_key] = 8.0

            q_col1, q_col2, q_col3 = st.columns(3)
            if q_col1.button("Love (9.5)", key=f"btn_love_{card_key}"):
                st.session_state[slider_key] = 9.5
                st.rerun()
            if q_col2.button("Like (8.5)", key=f"btn_like_{card_key}"):
                st.session_state[slider_key] = 8.5
                st.rerun()
            if q_col3.button("Dislike (3.0)", key=f"btn_dislike_{card_key}"):
                st.session_state[slider_key] = 3.0
                st.rerun()

            chosen_rating: float = float(
                st.select_slider(
                    "Grade (1.0–10.0, step 0.5)",
                    options=[
                        round(RATING_MIN + i * RATING_STEP, 1)
                        for i in range(int((RATING_MAX - RATING_MIN) / RATING_STEP) + 1)
                    ],
                    key=slider_key,
                )
            )

            act1, act2, act3, act4 = st.columns(4)
            if act1.button("Confirm Rating", key=f"confirm_rating_{card_key}"):
                confirmed_score = normalize_rating(chosen_rating)
                derived_status: TitleStatus = (
                    "disliked"
                    if (confirmed_score is not None and confirmed_score <= 4.0)
                    else "watched"
                )
                upsert_title(
                    TitleRecord(
                        title=item.title,
                        media_type=item.media_type,
                        release_year=item.year,
                        rating=confirmed_score,
                        tmdb_rating=item.rating,
                        status=derived_status,
                        is_wildcard=item.is_wildcard,
                        reason=item.match_reason,
                        tmdb_id=item.tmdb_id,
                    )
                )
                record_recommendation_feedback(
                    title=item.title,
                    media_type=item.media_type,
                    release_year=item.year,
                    tmdb_id=item.tmdb_id,
                    action="accepted",
                )
                st.toast(
                    f"Confirmed {item.title}: {confirmed_score}/10 ({derived_status})"
                )
                st.rerun()

            if act2.button("Save Watched State", key=f"save_watched_{card_key}"):
                next_status: TitleStatus = (
                    "watched" if watched_checked else "recommended"
                )
                upsert_title(
                    TitleRecord(
                        title=item.title,
                        media_type=item.media_type,
                        release_year=item.year,
                        rating=None,
                        tmdb_rating=item.rating,
                        status=next_status,
                        is_wildcard=item.is_wildcard,
                        reason=item.match_reason,
                        tmdb_id=item.tmdb_id,
                    )
                )
                if next_status == "watched":
                    record_recommendation_feedback(
                        title=item.title,
                        media_type=item.media_type,
                        release_year=item.year,
                        tmdb_id=item.tmdb_id,
                        action="accepted",
                    )
                st.toast(f"{item.title} marked as {next_status}")
                st.rerun()

            if act3.button("Ask Me Another Time", key=f"ask_later_{card_key}"):
                fb_res = record_recommendation_feedback(
                    title=item.title,
                    media_type=item.media_type,
                    release_year=item.year,
                    tmdb_id=item.tmdb_id,
                    action="ask_later",
                )
                st.session_state.recs = [
                    r for i, r in enumerate(st.session_state.recs) if i != idx
                ]
                msg = (
                    f"'{item.title}' permanently suppressed after 3 rejections."
                    if fb_res.permanently_excluded
                    else f"Deferred '{item.title}' ({fb_res.reject_count}/3 before permanent exclusion)."
                )
                st.toast(msg)
                st.rerun()

            if act4.button("Not For Me", key=f"not_for_me_{card_key}"):
                fb_res = record_recommendation_feedback(
                    title=item.title,
                    media_type=item.media_type,
                    release_year=item.year,
                    tmdb_id=item.tmdb_id,
                    action="not_for_me",
                )
                st.session_state.recs = [
                    r for i, r in enumerate(st.session_state.recs) if i != idx
                ]
                msg = (
                    f"'{item.title}' permanently excluded after 3 rejections."
                    if fb_res.permanently_excluded
                    else f"Recorded 'Not for me' for '{item.title}' ({fb_res.reject_count}/3)."
                )
                st.toast(msg)
                st.rerun()

# ==============================================================================
# TAB 2: MY LIBRARY & INDIVIDUAL TITLE INSPECTOR
# ==============================================================================
with tab_lib:
    records: list[TitleRecord] = list_titles()
    st.write(f"Total entries in library: **{len(records)}**")

    if records:
        f_col1, f_col2, f_col3, f_col4 = st.columns([2, 1, 1, 1])
        search_q: str = (
            f_col1.text_input(
                "Search title", placeholder="Filter by title...", key="lib_search_q"
            )
            .strip()
            .lower()
        )
        status_filter: str = f_col2.selectbox(
            "Status",
            ["all", "liked", "watched", "disliked", "recommended"],
            key="lib_status_filter",
        )
        type_filter: str = f_col3.selectbox(
            "Type", ["all", "movie", "tv"], key="lib_type_filter"
        )
        unrated_only: bool = f_col4.checkbox("Unrated only", key="lib_unrated_only")

        filtered_records: list[TitleRecord] = [
            r
            for r in records
            if (not search_q or search_q in r.title.lower())
            and (status_filter == "all" or r.status == status_filter)
            and (type_filter == "all" or r.media_type == type_filter)
            and (not unrated_only or r.rating is None)
        ]

        st.caption(f"Showing {len(filtered_records)} of {len(records)} titles")
        st.dataframe(
            [rec.__dict__ for rec in filtered_records],
            width="stretch",
            hide_index=True,
        )

        st.divider()
        st.subheader("Title Reminder, Grading & Review")
        picker_pool = filtered_records if filtered_records else records
        options_map: dict[str, TitleRecord] = {
            f"[{r.id}] {r.title} ({r.media_type.upper()}, {r.release_year or 'n/a'}) · status={r.status} · rating={r.rating if r.rating is not None else 'unrated'}": r
            for r in picker_pool
            if r.id is not None
        }
        if options_map:
            selected_label: str = st.selectbox(
                "Select title to inspect or grade",
                list(options_map.keys()),
                key="lib_sel_record",
            )
            selected_rec: TitleRecord = options_map[selected_label]
            assert selected_rec.id is not None

            if st.button("Fetch Live TMDB / IMDb Reminder", key="btn_inspect_live"):
                with st.spinner("Fetching title details on demand..."):
                    st.session_state.inspected_details = fetch_title_inspection_details(
                        selected_rec, region=current_settings.region
                    )
                    st.session_state.inspected_record_id = selected_rec.id

            inspected: InspectedTitleDetails | None = st.session_state.inspected_details
            if (
                inspected is not None
                and st.session_state.inspected_record_id == selected_rec.id
            ):
                i_col1, i_col2 = st.columns([1, 4])
                with i_col1:
                    if inspected.poster_url:
                        st.image(inspected.poster_url, width=160)
                with i_col2:
                    yr_str = str(inspected.year) if inspected.year else "n/a"
                    tmdb_rt_str = (
                        f"{inspected.tmdb_rating:.1f}/10"
                        if inspected.tmdb_rating is not None
                        else "n/a"
                    )
                    st.markdown(
                        f"**{inspected.title}** ({yr_str}) · TMDB {tmdb_rt_str}"
                    )
                    if inspected.tagline:
                        st.caption(f"*{inspected.tagline}*")
                    if inspected.genres:
                        st.caption(f"Genres: {', '.join(inspected.genres)}")
                    if inspected.overview:
                        st.write(inspected.overview)
                    links_parts: list[str] = []
                    if inspected.tmdb_url:
                        links_parts.append(f"[Open on TMDB]({inspected.tmdb_url})")
                    if inspected.imdb_url:
                        links_parts.append(f"[Open on IMDb]({inspected.imdb_url})")
                    if links_parts:
                        st.markdown(" · ".join(links_parts))

            with st.form(f"edit_entry_form_{selected_rec.id}"):
                edit_has_rating: bool = st.checkbox(
                    "Set / Keep numeric rating (1.0–10.0)",
                    value=selected_rec.rating is not None,
                )
                edit_rating_val: float = float(
                    st.slider(
                        "Rating (1.0–10.0, step 0.5)",
                        RATING_MIN,
                        RATING_MAX,
                        float(
                            selected_rec.rating
                            if selected_rec.rating is not None
                            else 7.5
                        ),
                        RATING_STEP,
                    )
                )
                status_choices: list[TitleStatus] = [
                    "liked",
                    "watched",
                    "disliked",
                    "recommended",
                ]
                edit_status: TitleStatus = st.selectbox(
                    "Status",
                    options=status_choices,
                    index=status_choices.index(selected_rec.status),
                )
                edit_notes: str = st.text_input("Notes", value=selected_rec.notes)
                edit_review: str = st.text_area(
                    "Your Review", value=selected_rec.review_text, height=90
                )

                if st.form_submit_button("Confirm & Save Changes"):
                    final_rating = (
                        normalize_rating(edit_rating_val) if edit_has_rating else None
                    )
                    rating_changed = final_rating != selected_rec.rating
                    final_status: TitleStatus = (
                        "watched"
                        if (rating_changed and edit_status == "recommended")
                        else edit_status
                    )
                    update_title_user_evaluation(
                        title_id=selected_rec.id,
                        rating=final_rating,
                        status=final_status,
                        notes=edit_notes,
                        review_text=edit_review,
                    )
                    st.success(f"Updated '{selected_rec.title}'.")
                    st.rerun()

            if selected_rec.review_text.strip():
                st.caption(
                    "IMDb does not provide a public write API for user reviews; "
                    "copy your review text below and paste it on the IMDb review page."
                )
                st.code(selected_rec.review_text, language=None)
                if selected_rec.imdb_id:
                    st.link_button(
                        "Open IMDb Reviews Page",
                        f"https://www.imdb.com/title/{selected_rec.imdb_id}/reviews",
                    )

            if st.button("Delete Selected Entry", key="btn_delete_selected"):
                delete_title_by_id(selected_rec.id)
                st.success(f"Deleted {selected_label}")
                st.rerun()
    else:
        st.info(
            "Your library is empty. Import history on the 'Import & Maintenance' tab."
        )

# ==============================================================================
# TAB 3: IMPORT & DATABASE MAINTENANCE
# ==============================================================================
with tab_maint:
    maint_records: list[TitleRecord] = list_titles()
    st.subheader("Library Cleanup & ID Matching")
    st.write(f"Current SQLite title count: **{len(maint_records)}**")

    lib_status_msg = st.session_state.pop("lib_status_msg", "")
    if lib_status_msg:
        st.success(lib_status_msg)

    c_tool1, c_tool2, c_tool3 = st.columns([1, 1, 1])
    with c_tool1:
        if st.button("Run Full Cleanup", width="stretch"):
            progress_bar = st.progress(0, text="Running cleanup passes...")
            status_slot = st.empty()

            def _update_cleanup_ui(current: int, total: int, label: str) -> None:
                pct = min(1.0, current / max(1, total))
                progress_bar.progress(pct, text=label)
                status_slot.caption(label)

            stats = run_full_cleanup(on_progress=_update_cleanup_ui)
            progress_bar.empty()
            status_slot.empty()
            st.session_state["lib_status_msg"] = (
                f"Full cleanup finished in {stats['passes']} pass(es) — "
                f"consolidated {stats['seasons_consolidated']} TV seasons row(s), "
                f"collapsed/removed {stats['episodes_collapsed']} episode/bonus row(s), "
                f"reconciled {stats['ratings_reconciled']} Netflix rating row(s)."
            )
            st.rerun()

    with c_tool2:
        if st.button("Sync Missing TMDB/IMDb IDs", width="stretch"):
            progress_bar = st.progress(0, text="Starting ID lookup...")
            status_slot = st.empty()

            def _update_ui(current: int, total: int, label: str) -> None:
                pct = min(1.0, current / max(1, total))
                progress_bar.progress(pct, text=label)
                status_slot.caption(label)

            report = backfill_missing_ids(
                maint_records, current_settings, on_progress=_update_ui
            )
            total_merged_dups = 0
            for updated_rec in report.updated_records:
                _, merged_here = save_canonical_record(updated_rec)
                total_merged_dups += merged_here

            post_stats = run_full_cleanup(on_progress=_update_ui)

            remaining_ids = {r.id for r in list_titles() if r.id is not None}
            st.session_state.unmatched_queue = [
                u for u in report.unmatched if u.record.id in remaining_ids
            ]

            progress_bar.empty()
            status_slot.empty()
            st.session_state["lib_status_msg"] = (
                f"ID sync done: scanned {report.scanned}, canonicalized {len(report.updated_records)}, "
                f"auto-merged {total_merged_dups} duplicate(s), post-sync cleanup merged "
                f"{post_stats['episodes_collapsed'] + post_stats['ratings_reconciled']} row(s), "
                f"queued {len(st.session_state.unmatched_queue)} for review."
            )
            st.rerun()

    with c_tool3:
        confirm_wipe = st.checkbox("Confirm wipe all entries", key="confirm_wipe_db")
        st.button(
            "Empty Library",
            disabled=not confirm_wipe,
            on_click=handle_empty_library,
            width="stretch",
        )
        wipe_msg = st.session_state.pop("wipe_status_msg", "")
        if wipe_msg:
            st.success(wipe_msg)

    unmatched_queue: list[UnmatchedTitleEntry] = st.session_state.unmatched_queue
    if unmatched_queue:
        st.divider()
        page_size = 15
        total_pages = max(1, (len(unmatched_queue) + page_size - 1) // page_size)
        page_num = int(
            st.number_input(
                f"Unmatched review page (1–{total_pages}, {len(unmatched_queue)} total)",
                min_value=1,
                max_value=total_pages,
                value=1,
                key="unmatched_page_num",
            )
        )
        start_idx = (page_num - 1) * page_size
        end_idx = min(len(unmatched_queue), start_idx + page_size)

        st.subheader(
            f"Resolve Unmatched Titles (showing {start_idx + 1}–{end_idx} of {len(unmatched_queue)})"
        )

        applied_indices: set[int] = set()
        merged_from_picker = 0

        for idx in range(start_idx, end_idx):
            entry = unmatched_queue[idx]
            rec = entry.record
            stable_id = rec.id if rec.id is not None else f"row_{idx}"

            with st.expander(
                f"{rec.title} [{rec.media_type.upper()}, {rec.release_year or 'n/a'}] — {entry.reason}",
                expanded=idx < start_idx + 3,
            ):
                custom_q = st.text_input(
                    "Refine search query",
                    value=rec.title,
                    key=f"pick_q_{stable_id}",
                )
                custom_yr = st.number_input(
                    "Year filter (0 = any)",
                    min_value=0,
                    max_value=datetime.now().year,
                    value=rec.release_year or 0,
                    key=f"pick_yr_{stable_id}",
                )
                if st.button("Search TMDB Candidates", key=f"pick_search_{stable_id}"):
                    entry.candidates = search_candidates(
                        title=custom_q,
                        media_type=rec.media_type,
                        year=int(custom_yr) if custom_yr > 0 else None,
                        limit=6,
                    )

                if entry.candidates:
                    choice_map: dict[str, TmdbCandidate | None] = {
                        "Skip / Keep as-is": None
                    }
                    for c in entry.candidates:
                        yr_txt = str(c.year) if c.year else "n/a"
                        rt_txt = f"{c.rating}/10" if c.rating is not None else "n/a"
                        label = (
                            f"[{c.media_type.upper()}] {c.title} ({yr_txt}) "
                            f"· TMDB {rt_txt} [id:{c.tmdb_id}]"
                        )
                        choice_map[label] = c

                    selected_choice = st.radio(
                        "Choose match",
                        options=list(choice_map.keys()),
                        key=f"pick_radio_{stable_id}",
                    )
                    chosen_cand = choice_map[selected_choice]
                    if chosen_cand is not None:
                        if chosen_cand.poster_url:
                            st.image(chosen_cand.poster_url, width=110)
                        if chosen_cand.overview:
                            st.caption(chosen_cand.overview)

                    if st.button("Apply Match", key=f"pick_apply_{stable_id}"):
                        if chosen_cand is not None:
                            resolved = resolve_candidate_record(rec, chosen_cand)
                            _, merged_n = save_canonical_record(resolved)
                            merged_from_picker += merged_n
                        applied_indices.add(idx)
                else:
                    st.write(
                        "No candidates returned yet—try refining the search query."
                    )

        if applied_indices:
            st.session_state.unmatched_queue = [
                e for i, e in enumerate(unmatched_queue) if i not in applied_indices
            ]
            st.success(
                f"Resolved {len(applied_indices)} item(s) and merged {merged_from_picker} duplicate(s)."
            )
            st.rerun()

    st.divider()
    st.subheader("1. Import IMDb Ratings CSV")
    imdb_file = st.file_uploader(
        "Upload IMDb ratings export (.csv)", type=["csv"], key="imdb_up"
    )
    if imdb_file is not None and st.button("Import IMDb Ratings CSV"):
        imported_imdb: int = import_imdb_ratings_csv(imdb_file.getvalue())
        st.success(f"Imported/updated {imported_imdb} IMDb rating entries.")

    st.divider()
    st.subheader(
        "2. Import JSON Watch History / Reviews (IMDb Reviews or Prime Video JSON)"
    )
    rev_file = st.file_uploader("Upload JSON list (.json)", type=["json"], key="rev_up")
    if rev_file is not None and st.button("Import JSON File"):
        imported_rev: int = import_reviews_json(rev_file.getvalue())
        st.success(f"Imported/updated {imported_rev} entries from JSON.")

    st.divider()
    st.subheader("3. Import Netflix Archive CSVs (Filtered by Profile)")
    nf_profile: str = st.text_input(
        "Your Netflix Profile Name (leave blank to import all profiles)",
        value=NETFLIX_PROFILE,
        placeholder="e.g., Miron",
        key="nf_profile_input",
    )

    nf_view_file = st.file_uploader(
        "Upload Netflix ViewingActivity.csv", type=["csv"], key="nf_view_up"
    )
    if nf_view_file is not None and st.button("Import Netflix Viewing CSV"):
        imported_nf_view: int = import_netflix_viewing_csv(
            nf_view_file.getvalue(), profile_name=nf_profile
        )
        st.success(
            f"Imported/updated {imported_nf_view} unique Netflix viewing entries."
        )

    nf_rate_file = st.file_uploader(
        "Upload Netflix Ratings.csv (optional)", type=["csv"], key="nf_rate_up"
    )
    if nf_rate_file is not None and st.button("Import Netflix Ratings CSV"):
        imported_nf_rate: int = import_netflix_ratings_csv(
            nf_rate_file.getvalue(), profile_name=nf_profile
        )
        st.success(f"Imported/updated {imported_nf_rate} Netflix rating entries.")

    st.divider()
    st.subheader("4. Batch Import From Local `data/imports` Folder")
    imports_dir: Path = BASE_DIR / "data" / "imports"
    imports_dir.mkdir(parents=True, exist_ok=True)
    st.caption(f"Folder: `{imports_dir}`")

    if st.button("Scan & Import Files From data/imports"):
        file_bar = st.progress(0, text="Scanning import folder...")
        record_bar = st.progress(0, text="Waiting for records...")
        status_slot = st.empty()

        def _update_file_ui(current: int, total: int, label: str) -> None:
            file_bar.progress(min(1.0, current / max(1, total)), text=label)
            record_bar.progress(0, text=f"Preparing {label}...")

        def _update_record_ui(current: int, total: int, label: str) -> None:
            record_bar.progress(min(1.0, current / max(1, total)), text=label)
            status_slot.caption(label)

        total_imported, debug_lines = run_batch_import(
            imports_dir=imports_dir,
            nf_profile=nf_profile,
            on_file_progress=_update_file_ui,
            on_record_progress=_update_record_ui,
        )
        file_bar.empty()
        record_bar.empty()
        status_slot.empty()

        st.success(
            f"Processed `data/imports` folder — imported/updated {total_imported} records."
        )
        with st.expander("Import debug log", expanded=total_imported == 0):
            for line in debug_lines:
                st.write(line)
