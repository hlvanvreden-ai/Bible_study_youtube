import os
import re
from datetime import datetime

import gspread
from googleapiclient.http import MediaIoBaseDownload

from config_clients import (
    DEFAULT_TAG_LIBRARY,
    SAST_TZ,
    drive_service,
    sheet,
    sheets_call_with_retry,
    spreadsheet,
)

# Operational sheet state populated by init_sheet_state()
headers = []
records = []

STATUS_COL = None
SCHEDULE_COL = None
FORMAT_COL = None
YOUTUBE_URL_COL = None
MUSIC_TRACK_COL = None
BG_IMAGE_COL = None
SOCIAL_POST_COL = None
COMMENT_STATUS_COL = None
PLAYLIST_STATUS_COL = None
MIX_LEVEL_COL = None
SPINOFF_STATUS_COL = None
ALT_TITLE_COL = None
ALT_HOOK_COL = None

_TAG_LIBRARY_CACHE = None


def find_column(header_name):
    wanted = header_name.strip().casefold()
    for index, value in enumerate(headers, start=1):
        if str(value).strip().casefold() == wanted:
            return index
    return None


def ensure_column(header_name):
    column = find_column(header_name)
    if column is not None:
        return column
    column = len(headers) + 1
    if column > sheet.col_count:
        sheets_call_with_retry(sheet.add_cols, column - sheet.col_count)
    sheets_call_with_retry(sheet.update_cell, 1, column, header_name)
    headers.append(header_name)
    print(f"Added missing spreadsheet header: {header_name} (column {column}).")
    return column


def init_sheet_state():
    """Load Sheet1 headers, ensure operational columns exist, and fetch all rows."""
    global headers, records
    global STATUS_COL, SCHEDULE_COL, FORMAT_COL, YOUTUBE_URL_COL
    global MUSIC_TRACK_COL, BG_IMAGE_COL, SOCIAL_POST_COL, COMMENT_STATUS_COL
    global PLAYLIST_STATUS_COL, MIX_LEVEL_COL, SPINOFF_STATUS_COL
    global ALT_TITLE_COL, ALT_HOOK_COL

    headers = sheets_call_with_retry(sheet.row_values, 1)

    STATUS_COL = ensure_column("Video Status")
    SCHEDULE_COL = ensure_column("Scheduled Date")
    FORMAT_COL = ensure_column("Video Format")
    YOUTUBE_URL_COL = ensure_column("YouTube URL")
    MUSIC_TRACK_COL = ensure_column("Music Track")
    BG_IMAGE_COL = ensure_column("Background Image")
    SOCIAL_POST_COL = ensure_column("Social Post")
    COMMENT_STATUS_COL = ensure_column("Comment Status")
    PLAYLIST_STATUS_COL = ensure_column("Playlist Status")
    MIX_LEVEL_COL = ensure_column("Mix Level")
    SPINOFF_STATUS_COL = ensure_column("Spinoff Status")
    ALT_TITLE_COL = ensure_column("Alt Title")
    ALT_HOOK_COL = ensure_column("Alt Thumbnail Hook")

    valid_headers = [str(h).strip() for h in headers if str(h).strip()]
    records = sheets_call_with_retry(sheet.get_all_records, expected_headers=valid_headers)
    return records


def value_from_row(row, *possible_names, default=""):
    """Case-insensitive spreadsheet field lookup."""
    lowered = {str(key).strip().casefold(): value for key, value in row.items()}
    for name in possible_names:
        key = name.strip().casefold()
        if key in lowered and lowered[key] is not None:
            return lowered[key]
    return default


# --- TAG LIBRARY ---
def load_tag_library():
    """Load the approved discovery tag database from 'TagLibrary' (with built-in fallback)."""
    global _TAG_LIBRARY_CACHE
    if _TAG_LIBRARY_CACHE is not None:
        return _TAG_LIBRARY_CACHE

    loaded = []
    seen = set()
    try:
        tag_ws = spreadsheet.worksheet("TagLibrary")
        rows = sheets_call_with_retry(tag_ws.get_all_values)
        for row_idx, row in enumerate(rows):
            if not row:
                continue
            raw_tag = str(row[0] or "").strip()
            raw_theme = str(row[1] or "").strip() if len(row) > 1 else ""
            if row_idx == 0 and raw_tag.casefold() in ("tag", "tags", "keyword", "keywords"):
                continue
            clean_tag = re.sub(r"[^A-Za-z0-9 '&-]", "", raw_tag).strip()
            if not clean_tag or len(clean_tag) > 30:
                continue
            key = clean_tag.casefold()
            if key not in seen:
                seen.add(key)
                loaded.append((clean_tag, raw_theme))
        if loaded:
            print(f"Loaded {len(loaded)} approved tags from 'TagLibrary' worksheet.")
    except gspread.WorksheetNotFound:
        print("NOTE: 'TagLibrary' worksheet not found; using built-in universal tag library.")
    except Exception as exc:
        print(f"WARNING: Could not read 'TagLibrary' worksheet ({exc}); using built-in universal tag library.")

    if not loaded:
        loaded = list(DEFAULT_TAG_LIBRARY)

    _TAG_LIBRARY_CACHE = loaded
    return _TAG_LIBRARY_CACHE


def select_tags_from_library(raw_selected_tags, study_text, max_tags=14, max_total_chars=460):
    """Match Gemini's selected tags strictly against 'TagLibrary' and enforce YouTube limits."""
    library = load_tag_library()
    canonical_by_fold = {tag.casefold(): tag for tag, _ in library}

    chosen = []
    seen = set()

    def try_add(candidate):
        key = str(candidate or "").strip().casefold()
        if not key or key in seen or key not in canonical_by_fold:
            return False
        canonical = canonical_by_fold[key]
        current_chars = sum(len(t) + 2 for t in chosen)
        if current_chars + len(canonical) + 2 > max_total_chars:
            return False
        seen.add(key)
        chosen.append(canonical)
        return True

    if isinstance(raw_selected_tags, list):
        for item in raw_selected_tags:
            if len(chosen) >= max_tags:
                break
            try_add(item)

    if len(chosen) < max_tags:
        haystack = str(study_text or "").casefold()
        hay_words = set(re.findall(r"[a-z]+", haystack))
        scored = []
        for idx, (tag, theme) in enumerate(library):
            if tag.casefold() in seen:
                continue
            score = 0
            if tag.casefold() in haystack:
                score += 10
            tag_words = [w for w in re.findall(r"[a-z]+", tag.casefold()) if len(w) >= 4]
            score += sum(3 for w in tag_words if w in hay_words)
            theme_words = [w for w in re.findall(r"[a-z]+", theme.casefold()) if len(w) >= 4]
            score += sum(1 for w in theme_words if w in hay_words)
            scored.append((score, -idx, tag))
        scored.sort(reverse=True)
        for _, _, tag in scored:
            if len(chosen) >= max_tags:
                break
            try_add(tag)

    return chosen


# --- PERSISTENT 1-BASED MEDIA ROTATION STATE (_PipelineState TAB) ---
def get_or_create_state_sheet():
    """Return (or create) the '_PipelineState' tab storing persistent 1-based media indices."""
    try:
        return spreadsheet.worksheet("_PipelineState")
    except gspread.WorksheetNotFound:
        ws = sheets_call_with_retry(spreadsheet.add_worksheet, title="_PipelineState", rows=20, cols=4)
        sheets_call_with_retry(
            ws.update,
            "A1:C3",
            [
                ["Key", "Value", "Updated (SAST)"],
                ["LAST_BG_INDEX", "0", datetime.now(SAST_TZ).isoformat(timespec="seconds")],
                ["LAST_MUSIC_INDEX", "0", datetime.now(SAST_TZ).isoformat(timespec="seconds")],
            ],
        )
        print("Created '_PipelineState' worksheet for persistent media rotation counters.")
        return ws


def read_state_index(state_ws, key_name):
    """Read integer counter (0 means none used yet; 1..N are 1-based indices) from _PipelineState."""
    rows = sheets_call_with_retry(state_ws.get_all_values)
    for row in rows[1:]:
        if row and str(row[0]).strip() == key_name:
            try:
                return int(str(row[1]).strip())
            except ValueError:
                return 0
    return 0


def write_state_index(state_ws, key_name, new_value):
    """Update integer counter in _PipelineState."""
    rows = sheets_call_with_retry(state_ws.get_all_values)
    now_sast = datetime.now(SAST_TZ).isoformat(timespec="seconds")
    for idx, row in enumerate(rows[1:], start=2):
        if row and str(row[0]).strip() == key_name:
            sheets_call_with_retry(
                state_ws.update,
                f"B{idx}:C{idx}",
                [[str(new_value), now_sast]],
            )
            return
    sheets_call_with_retry(state_ws.append_row, [key_name, str(new_value), now_sast])


def get_next_rotated_drive_asset(folder_name, state_key, asset_kind="image"):
    """Rotate dynamically through matching Drive assets using _PipelineState."""
    if not folder_name:
        return None, None
    try:
        escaped_folder = folder_name.replace("\\", "\\\\").replace("'", "\\'")
        q_folder = (
            f"name = '{escaped_folder}' and "
            "mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        )
        folders = (
            drive_service.files()
            .list(q=q_folder, fields="files(id,name)", pageSize=1)
            .execute()
            .get("files", [])
        )
        if not folders:
            print(f"WARNING: Drive folder '{folder_name}' not found.")
            return None, None

        folder_id = folders[0]["id"]
        mime_filter = (
            "mimeType contains 'audio/'"
            if asset_kind == "audio"
            else "mimeType contains 'image/'"
        )
        q_files = f"'{folder_id}' in parents and {mime_filter} and trashed = false"
        files = (
            drive_service.files()
            .list(q=q_files, orderBy="name", fields="files(id,name)", pageSize=1000)
            .execute()
            .get("files", [])
        )
        total_count = len(files)
        if total_count == 0:
            print(f"WARNING: Drive folder '{folder_name}' contains 0 {asset_kind} files.")
            return None, None

        state_ws = get_or_create_state_sheet()
        last_idx = read_state_index(state_ws, state_key)
        next_idx = last_idx + 1
        if next_idx < 1 or next_idx > total_count:
            next_idx = 1

        chosen = files[next_idx - 1]
        write_state_index(state_ws, state_key, next_idx)
        print(
            f"Rotated '{folder_name}': {state_key} {last_idx} -> {next_idx} of {total_count} "
            f"('{chosen['name']}', id={chosen['id']})."
        )
        return chosen["id"], chosen["name"]
    except Exception as exc:
        print(f"WARNING: Could not rotate Drive folder '{folder_name}': {exc}")
        return None, None


def download_drive_asset(
    file_ref,
    out_prefix,
    fallback_folder_name="",
    state_key="",
    asset_kind="image",
):
    """Download a single Drive asset (explicit ref or rotated from folder)."""
    value = str(file_ref or "").strip()
    if value.casefold() == "none":
        return "", ""
    if value and os.path.isfile(value):
        return value, value

    file_id = None
    original_name = "asset.bin"

    if value.casefold() != "auto":
        match = re.search(r"/d/([A-Za-z0-9_-]{20,})", value) or re.search(
            r"[?&]id=([A-Za-z0-9_-]{20,})", value
        )
        if match:
            file_id = match.group(1)
        elif re.fullmatch(r"[A-Za-z0-9_-]{25,}", value):
            file_id = value

    try:
        if file_id:
            metadata = drive_service.files().get(fileId=file_id, fields="name").execute()
            original_name = metadata.get("name", "asset.bin")
        elif value and value.casefold() != "auto":
            escaped_name = value.replace("\\", "\\\\").replace("'", "\\'")
            result = (
                drive_service.files()
                .list(
                    q=f"name = '{escaped_name}' and trashed = false",
                    fields="files(id,name)",
                    pageSize=1,
                )
                .execute()
            )
            matches = result.get("files", [])
            if matches:
                file_id = matches[0]["id"]
                original_name = matches[0]["name"]

        if not file_id and fallback_folder_name and state_key:
            if value and value.casefold() != "auto":
                print(f"Drive asset '{value[:60]}' is a text prompt; rotating from '{fallback_folder_name}'.")
            file_id, original_name = get_next_rotated_drive_asset(
                fallback_folder_name,
                state_key=state_key,
                asset_kind=asset_kind,
            )

        if not file_id:
            return "", ""

        extension = os.path.splitext(original_name)[1] or ".bin"
        local_path = f"{out_prefix}{extension}"
        request = drive_service.files().get_media(fileId=file_id)
        with open(local_path, "wb") as output:
            downloader = MediaIoBaseDownload(output, request)
            complete = False
            while not complete:
                _, complete = downloader.next_chunk()
        print(f"Downloaded Drive asset '{original_name}' ({file_id}) to {local_path}.")
        return local_path, file_id
    except Exception as exc:
        print(f"WARNING: Could not download Drive asset '{value}': {exc}")
        return "", ""


def download_multiple_drive_assets(
    file_ref,
    out_prefix,
    count=1,
    fallback_folder_name="",
    state_key="",
    asset_kind="image",
):
    """
    Download `count` distinct Drive assets (e.g., 4 rotating background images for
    Teaching videos). Honors an explicit `file_ref` as asset #1, then rotates the
    remaining assets from `fallback_folder_name`. Returns `(local_paths, file_ids)`.
    """
    target_count = max(1, int(count))
    if str(file_ref or "").strip().casefold() == "none":
        return [], []

    paths = []
    file_ids = []
    seen_ids = set()

    for idx in range(target_count):
        ref_for_slot = file_ref if idx == 0 else "auto"
        slot_prefix = out_prefix if target_count == 1 else f"{out_prefix}_{idx + 1}"
        local_path, fid = download_drive_asset(
            ref_for_slot,
            slot_prefix,
            fallback_folder_name=fallback_folder_name,
            state_key=state_key,
            asset_kind=asset_kind,
        )
        if not local_path:
            break
        if fid and fid in seen_ids:
            # Folder had fewer than target_count files and wrapped around.
            break
        if fid:
            seen_ids.add(fid)
        paths.append(local_path)
        file_ids.append(fid)

    return paths, file_ids
