from collections.abc import Callable
from pathlib import Path
import streamlit as st
from db import clear_all_titles
from importers import import_file_bytes

ProgressFn = Callable[[int, int, str], None] | None


def parse_csv_tokens(raw_text: str, uppercase: bool = False) -> list[str]:
    tokens: list[str] = []
    for part in raw_text.split(","):
        cleaned = part.strip()
        if cleaned:
            tokens.append(cleaned.upper() if uppercase else cleaned.lower())
    return tokens


def run_batch_import(
    imports_dir: Path,
    nf_profile: str,
    on_file_progress: ProgressFn = None,
    on_record_progress: ProgressFn = None,
) -> tuple[int, list[str]]:
    files = [p for p in sorted(imports_dir.iterdir()) if p.is_file()]
    total_files = len(files)
    total_imported = 0
    debug_lines: list[str] = [
        f"Directory: {imports_dir}",
        f"Files found: {total_files}",
        (
            f"Netflix profile filter: {nf_profile!r}"
            if nf_profile.strip()
            else "Netflix profile filter: <all profiles>"
        ),
    ]

    if total_files == 0:
        debug_lines.append("No regular files found in import folder.")
        return 0, debug_lines

    for idx, file_path in enumerate(files, start=1):
        if on_file_progress is not None:
            on_file_progress(
                idx, total_files, f"File ({idx}/{total_files}): {file_path.name}"
            )

        def _per_file_record_cb(
            written: int,
            total_recs: int,
            current_title: str,
            _idx: int = idx,
            _name: str = file_path.name,
        ) -> None:
            if on_record_progress is not None:
                on_record_progress(
                    written,
                    total_recs,
                    f"{_name} — {written:,}/{total_recs:,} written ({current_title})",
                )

        try:
            raw_bytes = file_path.read_bytes()
            handler_name, count = import_file_bytes(
                filename=file_path.name,
                raw_bytes=raw_bytes,
                nf_profile=nf_profile,
                on_record_progress=_per_file_record_cb,
            )
            total_imported += count
            debug_lines.append(
                f"- OK {file_path.name} ({len(raw_bytes):,} bytes) -> {handler_name}: {count} records"
            )
        except Exception as exc:
            debug_lines.append(f"- ERR {file_path.name}: {type(exc).__name__}: {exc}")

    return total_imported, debug_lines


def handle_empty_library() -> None:
    removed = clear_all_titles()
    st.session_state["confirm_wipe_db"] = False
    st.session_state["wipe_status_msg"] = f"Cleared {removed} entries from SQLite."
