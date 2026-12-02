from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv
import streamlit as st
from config import BASE_DIR
from db import (
    clear_all_titles,
    consolidate_tv_series,
    delete_title_by_id,
    init_db,
    list_titles,
    load_settings,
    save_settings,
    upsert_title,
)
from importers import (
    import_imdb_ratings_csv,
    import_netflix_ratings_csv,
    import_netflix_viewing_csv,
    import_reviews_json,
)
from models import (
    EnrichedRecommendation,
    MediaType,
    TasteSettings,
    TitleRecord,
    TitleStatus,
)
from recommender import generate_recommendations
from tmdb import backfill_missing_ids, search_and_enrich

load_dotenv()


def _handle_empty_library() -> None:
    removed = clear_all_titles()
    st.session_state["confirm_wipe_db"] = False
    st.session_state["wipe_status_msg"] = f"Cleared {removed} entries from SQLite."


st.set_page_config(page_title="MironWatch — Personal Taste Engine", layout="wide")
init_db()

if "recs" not in st.session_state:
    st.session_state.recs = []  # list[EnrichedRecommendation]
if "taste_summary" not in st.session_state:
    st.session_state.taste_summary = ""


def _parse_csv_tokens(raw_text: str, uppercase: bool = False) -> list[str]:
    tokens: list[str] = []
    for part in raw_text.split(","):
        cleaned = part.strip()
        if cleaned:
            tokens.append(cleaned.upper() if uppercase else cleaned.lower())
    return tokens


st.title("MironWatch — Personal Movie & TV Engine")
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

    if st.button("Save Taste Rules"):
        updated_settings = TasteSettings(
            surprise_pct=int(surprise_val),
            region=region_val,
            excluded_countries=_parse_csv_tokens(excl_countries_str, uppercase=True),
            excluded_languages=_parse_csv_tokens(excl_langs_str, uppercase=False),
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
        q_rating: float = float(st.slider("Rating (1-10)", 1.0, 10.0, 8.0, 0.5))
        raw_status = st.selectbox("Status", ["liked", "watched", "disliked"])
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
                    rating=q_rating,
                    notes=q_notes.strip(),
                    review_text=q_review.strip(),
                    status=q_status,
                )
            )
            st.success(f"Saved {q_title.strip()}")

tab_rec, tab_import, tab_lib = st.tabs(
    ["Recommendations", "Import History & Reviews", "My Library"]
)

with tab_rec:
    mood: str = st.text_input(
        "Session focus or mood (optional)",
        placeholder="e.g., tense espionage drama, limited series",
    )
    batch_size: int = int(
        st.number_input("Number of suggestions", min_value=3, max_value=12, value=6)
    )

    if st.button("Generate Recommendations", type="primary"):
        history: list[TitleRecord] = list_titles()
        active_settings: TasteSettings = load_settings()

        with st.spinner("Analyzing taste, reviews, and surprise split..."):
            plan = generate_recommendations(
                history=history,
                settings=active_settings,
                mood_prompt=mood,
                count=batch_size,
            )
            enriched: list[EnrichedRecommendation] = []
            for rec in plan.recommendations:
                candidate = search_and_enrich(
                    title=rec.title,
                    media_type=rec.media_type,
                    match_reason=rec.match_reason,
                    is_wildcard=rec.is_wildcard,
                    settings=active_settings,
                    year=rec.release_year,
                )
                if candidate is not None:
                    enriched.append(candidate)

            st.session_state.taste_summary = plan.taste_summary
            st.session_state.recs = enriched

    if st.session_state.taste_summary:
        st.info(f"**Taste Profile:** {st.session_state.taste_summary}")

    recs_list: list[EnrichedRecommendation] = st.session_state.recs
    for idx, item in enumerate(recs_list):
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
                f"{item.media_type.upper()} · TMDB {item.rating}/10 · {genres_label}"
            )
            st.write(item.overview)
            st.markdown(f"**Why it fits:** {item.match_reason}")
            st.caption(f"Streaming ({current_settings.region}): {providers_label}")

            b1, b2, b3 = st.columns(3)
            if b1.button("Like", key=f"like_{idx}"):
                upsert_title(
                    TitleRecord(
                        title=item.title,
                        media_type=item.media_type,
                        release_year=item.year,
                        rating=8.5,
                        status="liked",
                        is_wildcard=item.is_wildcard,
                        reason=item.match_reason,
                        tmdb_id=item.tmdb_id,
                    )
                )
                st.toast(f"Liked {item.title}")
            if b2.button("Watched", key=f"watch_{idx}"):
                upsert_title(
                    TitleRecord(
                        title=item.title,
                        media_type=item.media_type,
                        release_year=item.year,
                        rating=7.5,
                        status="watched",
                        is_wildcard=item.is_wildcard,
                        reason=item.match_reason,
                        tmdb_id=item.tmdb_id,
                    )
                )
                st.toast(f"Marked {item.title} watched")
            if b3.button("Dislike", key=f"dislike_{idx}"):
                upsert_title(
                    TitleRecord(
                        title=item.title,
                        media_type=item.media_type,
                        release_year=item.year,
                        rating=3.0,
                        status="disliked",
                        is_wildcard=item.is_wildcard,
                        reason=item.match_reason,
                        tmdb_id=item.tmdb_id,
                    )
                )
                st.toast(f"Disliked {item.title}")

with tab_import:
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
        total_imported: int = 0
        for file_path in sorted(imports_dir.iterdir()):
            if not file_path.is_file():
                continue
            raw_bytes = file_path.read_bytes()
            lower_name = file_path.name.lower()

            if lower_name.endswith(".json"):
                total_imported += import_reviews_json(raw_bytes)
            elif "rating" in lower_name and lower_name.endswith(".csv"):
                if "netflix" in lower_name:
                    total_imported += import_netflix_ratings_csv(
                        raw_bytes, profile_name=nf_profile
                    )
                else:
                    total_imported += import_imdb_ratings_csv(raw_bytes)
            elif "netflix" in lower_name and lower_name.endswith(".csv"):
                total_imported += import_netflix_viewing_csv(
                    raw_bytes, profile_name=nf_profile
                )
            elif lower_name.endswith(".csv"):
                total_imported += import_imdb_ratings_csv(raw_bytes)

        st.success(
            f"Processed `data/imports` folder — imported/updated {total_imported} records."
        )

with tab_lib:
    records: list[TitleRecord] = list_titles()
    st.write(f"Total entries in SQLite: **{len(records)}**")

    c_tool1, c_tool2, c_tool3 = st.columns([1, 1, 1])
    with c_tool1:
        if st.button("Consolidate TV Seasons", width="stretch"):
            merged = consolidate_tv_series()
            st.success(f"Merged {merged} duplicate/season TV rows.")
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
                records, current_settings, on_progress=_update_ui
            )
            for updated_rec in report.updated_records:
                upsert_title(updated_rec)

            progress_bar.empty()
            status_slot.empty()
            st.success(
                f"Done: scanned {report.scanned}, updated {len(report.updated_records)} "
                f"(TMDB +{report.tmdb_found}, IMDb +{report.imdb_found}, "
                f"already complete {report.skipped_complete})."
            )
            if report.errors:
                with st.expander(f"Lookup notes / misses ({len(report.errors)})"):
                    for err in report.errors[:25]:
                        st.write(f"- {err}")

    with c_tool3:
        confirm_wipe = st.checkbox("Confirm wipe all entries", key="confirm_wipe_db")
        st.button(
            "Empty Library",
            disabled=not confirm_wipe,
            on_click=_handle_empty_library,
            width="stretch",
        )
        wipe_msg = st.session_state.pop("wipe_status_msg", "")
        if wipe_msg:
            st.success(wipe_msg)

    if records:
        st.dataframe(
            [rec.__dict__ for rec in records],
            width="stretch",
            hide_index=True,
        )

        st.divider()
        st.subheader("Delete Single Entry")
        options_map: dict[str, int] = {
            f"[{r.id}] {r.title} ({r.media_type.upper()}, {r.release_year or 'n/a'})": r.id
            for r in records
            if r.id is not None
        }
        if options_map:
            selected_label: str = st.selectbox(
                "Select entry to remove", list(options_map.keys())
            )
            if st.button("Delete Selected Entry"):
                delete_title_by_id(options_map[selected_label])
                st.success(f"Deleted {selected_label}")
                st.rerun()
