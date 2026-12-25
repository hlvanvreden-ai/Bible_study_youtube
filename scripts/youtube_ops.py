import html
import json
import os
import re
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage

import gspread
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

import sheets_drive
from config_clients import (
    CATEGORY_PLAYLIST_IDS,
    NOTIFY_EMAIL,
    REVIEW_WEBAPP_URL,
    SAST_TZ,
    SMTP_PASS,
    SMTP_USER,
    extract_comment_id_from_status,
    generate_with_fallback,
    parse_json_response,
    sheets_call_with_retry,
    spreadsheet,
    youtube,
    youtube_video_id,
)

_CHANNEL_PLAYLIST_CACHE = None


def get_youtube_video_details(video_id):
    """Fetch current privacyStatus, publishedAt, and title from YouTube to verify row-to-video match."""
    resp = youtube.videos().list(part="snippet,status", id=video_id).execute()
    items = resp.get("items", [])
    if not items:
        return None
    item = items[0]
    snippet = item.get("snippet", {})
    status = item.get("status", {})
    return {
        "video_id": video_id,
        "yt_title": str(snippet.get("title", "")).strip(),
        "published_at": str(snippet.get("publishedAt", "")).strip(),
        "privacy_status": str(status.get("privacyStatus", "")).strip().lower(),
        "publish_at": str(status.get("publishAt", "")).strip(),
    }


def upload_video_and_thumbnail(
    video_path,
    thumbnail_path,
    youtube_title,
    youtube_description,
    final_tags,
    is_short=False,
    category_id="22",
):
    """Upload MP4 as Unlisted and attach custom thumbnail if present; returns video_id."""
    video_body = {
        "snippet": {
            "title": youtube_title,
            "description": youtube_description,
            "categoryId": str(category_id),
            "defaultLanguage": "en",
            "tags": final_tags,
        },
        "status": {
            "privacyStatus": "unlisted",
            "selfDeclaredMadeForKids": False,
            "embeddable": True,
        },
    }
    media = MediaFileUpload(
        video_path,
        mimetype="video/mp4",
        resumable=True,
        chunksize=8 * 1024 * 1024,
    )
    upload_request = youtube.videos().insert(
        part="snippet,status",
        body=video_body,
        media_body=media,
    )
    upload_response = None
    while upload_response is None:
        upload_status, upload_response = upload_request.next_chunk(num_retries=5)
        if upload_status is not None:
            print(f"YouTube upload progress: {int(upload_status.progress() * 100)}%")

    video_id = upload_response.get("id") if upload_response else None
    if not video_id:
        raise RuntimeError(f"YouTube upload returned no video ID: {upload_response}")

    if thumbnail_path and os.path.isfile(thumbnail_path):
        try:
            if is_short:
                time.sleep(8)
            youtube.thumbnails().set(
                videoId=video_id,
                media_body=MediaFileUpload(thumbnail_path, mimetype="image/jpeg"),
            ).execute()
            print(f"Custom thumbnail uploaded successfully for video {video_id}.")
        except Exception as thumb_err:
            print(f"WARNING: Custom thumbnail upload failed (video still uploaded): {thumb_err}")

    return video_id


def publish_video_public(video_id):
    """Flip an Unlisted/Private YouTube video immediately to Public."""
    youtube.videos().update(
        part="status",
        body={
            "id": video_id,
            "status": {
                "privacyStatus": "public",
                "selfDeclaredMadeForKids": False,
                "embeddable": True,
            },
        },
    ).execute()


def find_parent_study_title(parent_url):
    """Resolve a parent devotional's title from Sheet1 (or YouTube fallback) for Related Video guidance."""
    parent_vid = youtube_video_id(parent_url)
    if not parent_vid:
        return ""
    for rec in sheets_drive.records:
        rec_vid = youtube_video_id(sheets_drive.value_from_row(rec, "YouTube URL"))
        if rec_vid and rec_vid == parent_vid:
            title = str(sheets_drive.value_from_row(rec, "Title")).strip()
            if title:
                return title
    try:
        info = get_youtube_video_details(parent_vid)
        if info and info.get("yt_title"):
            return info["yt_title"]
    except Exception:
        pass
    return ""


def find_related_devotional_for_continue_study(current_row_number, category_name, exclude_video_id=""):
    """
    Find the most recently published (or pending-review) full-length Devotional
    in the same Category (or overall channel fallback) to link in 'Continue the Study'.
    Returns (display_title, canonical_watch_url) or ('', '').
    """
    target_cat = str(category_name or "").strip().casefold()
    same_cat_published = []
    same_cat_pending = []
    any_published = []

    for row_idx, rec in enumerate(sheets_drive.records, start=2):
        if row_idx == current_row_number:
            continue
        fmt = str(sheets_drive.value_from_row(rec, "Video Format", default="Devotional")).strip().casefold()
        if "short" in fmt:
            continue
        url = str(sheets_drive.value_from_row(rec, "YouTube URL")).strip()
        vid = youtube_video_id(url)
        if not vid or (exclude_video_id and vid == exclude_video_id):
            continue

        status = str(sheets_drive.value_from_row(rec, "Video Status")).strip().casefold()
        if status not in ("published", "pending review", "review", "approved", "scheduled"):
            continue

        title = str(sheets_drive.value_from_row(rec, "Title")).strip() or "Related Bible Study"
        sched = str(sheets_drive.value_from_row(rec, "Scheduled Date")).strip()
        rec_cat = str(sheets_drive.value_from_row(rec, "Category")).strip().casefold()
        watch_url = f"https://www.youtube.com/watch?v={vid}"
        entry = (sched, row_idx, title, watch_url)

        if target_cat and rec_cat == target_cat:
            if status == "published":
                same_cat_published.append(entry)
            else:
                same_cat_pending.append(entry)
        if status == "published":
            any_published.append(entry)

    for bucket in (same_cat_published, same_cat_pending, any_published):
        if bucket:
            bucket.sort(key=lambda item: (item[0], item[1]), reverse=True)
            _, _, best_title, best_url = bucket[0]
            return best_title, best_url

    return "", ""


# --- QUESTION-FIRST COMMENTS & REPLY SEEDING ---
def format_question_first_comment(social_post_text, fallback_study_title="", continue_study_block=""):
    """
    Restructure a YouTube comment so the reflective discussion question appears on Line 1
    (above the mobile 'Read more' fold), followed by the insight paragraphs and
    the clickable 'Continue the Study' link.
    """
    raw = str(social_post_text or "").strip()
    if not raw:
        base_q = f"What stood out to you most in today's study on {fallback_study_title}?"
        return f"{base_q}\n\n{continue_study_block}".strip() if continue_study_block else base_q

    lines = [line.strip() for line in raw.splitlines()]
    body_lines = []
    link_lines = []
    for line in lines:
        if not line:
            body_lines.append("")
        elif line.lower().startswith(("watch the full study:", "watch this short:", "📖 continue the study:")):
            link_lines.append(line)
        else:
            body_lines.append(line)

    body_text = re.sub(r"\n{3,}", "\n\n", "\n".join(body_lines)).strip()

    question_match = re.search(r"([^.!?\n]*\?)", body_text)
    if question_match:
        lead_question = question_match.group(1).strip()
        remaining = (body_text[:question_match.start()] + " " + body_text[question_match.end():]).strip()
        remaining = re.sub(r"[ \t]{2,}", " ", remaining)
        remaining = re.sub(r"\n{3,}", "\n\n", remaining).strip()
        assembled = f"💬 {lead_question}\n\n{remaining}" if remaining else f"💬 {lead_question}"
    else:
        assembled = body_text

    footer_links = []
    if continue_study_block:
        footer_links.append(continue_study_block.strip())
    for ln in link_lines:
        if ln not in "\n".join(footer_links):
            footer_links.append(ln)

    if footer_links:
        assembled = f"{assembled}\n\n" + "\n".join(footer_links)

    return assembled.strip()


def build_reply_seed_text(
    study_title,
    study_scripture="",
    is_short=False,
    parent_study_url="",
    related_dev_title="",
    related_dev_url="",
):
    """
    Build a concise author reply to seed underneath the top-level Question-First comment,
    giving viewers an immediate study anchor and direct next-video link.
    """
    verse_note = f" ({study_scripture})" if study_scripture else ""
    if is_short and parent_study_url:
        return (
            f"📖 Want to go deeper into {study_title}{verse_note}? "
            f"Watch the full verse-by-verse teaching here: {parent_study_url}\n\n"
            f"Drop your thoughts or prayer request above—we read every reply!"
        )
    if related_dev_url and related_dev_title:
        return (
            f"🙏 Praying this study on {study_title}{verse_note} strengthens your walk today.\n\n"
            f"Next up in this series — {related_dev_title}: {related_dev_url}"
        )
    return (
        f"🙏 Praying this study on {study_title}{verse_note} strengthens your walk today. "
        f"Share which verse spoke to you most—we read every reply!"
    )


def post_youtube_comment(video_id, comment_text, reply_seed_text=""):
    """
    Post a top-level Question-First comment on the YouTube video, optionally seed an
    initial author reply underneath it via comments().insert, and return a status
    string containing the comment ID so the review card can provide a 1-click Pin link.
    """
    text = str(comment_text or "").strip()
    if not video_id or not text:
        return "Skipped"
    try:
        response = youtube.commentThreads().insert(
            part="snippet",
            body={
                "snippet": {
                    "videoId": video_id,
                    "topLevelComment": {
                        "snippet": {
                            "textOriginal": text,
                        }
                    },
                }
            },
        ).execute()
        comment_id = response.get("id", "")
        print(f"Posted Question-First comment on YouTube video {video_id} (comment ID: {comment_id}).")

        reply_clean = str(reply_seed_text or "").strip()
        if comment_id and reply_clean:
            try:
                time.sleep(2)
                reply_resp = youtube.comments().insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "parentId": comment_id,
                            "textOriginal": reply_clean,
                        }
                    },
                ).execute()
                reply_id = reply_resp.get("id", "")
                print(f"Seeded author reply on comment {comment_id} (reply ID: {reply_id}).")
                return f"Posted + Reply Seeded (ID:{comment_id})"
            except Exception as reply_exc:
                print(f"WARNING: Top-level comment posted, but reply seeding failed: {reply_exc}")
                return f"Posted (ID:{comment_id})"

        return f"Posted (ID:{comment_id})" if comment_id else "Posted"
    except Exception as exc:
        detail = str(exc)
        if hasattr(exc, "content") and exc.content:
            try:
                err_json = json.loads(exc.content.decode("utf-8"))
                err_obj = err_json.get("error", {})
                reasons = [e.get("reason", "") for e in err_obj.get("errors", []) if e.get("reason")]
                detail = f"{','.join(reasons)}: {err_obj.get('message', detail)}"
            except Exception:
                pass
        print(f"WARNING: Could not post YouTube comment on {video_id}: {detail}")
        return f"Failed: {detail[:120]}"


# --- PLAYLIST ROUTING & SEO DESCRIPTION SYNC ---
def get_or_create_playlists_sheet():
    """Return (or create) the 'Playlists' worksheet for tracking & customizing playlist SEO descriptions."""
    try:
        return spreadsheet.worksheet("Playlists")
    except gspread.WorksheetNotFound:
        ws = sheets_call_with_retry(spreadsheet.add_worksheet, title="Playlists", rows=40, cols=6)
        sheets_call_with_retry(
            ws.update,
            "A1:F1",
            [[
                "Category",
                "Playlist ID",
                "Playlist URL",
                "Synced Description",
                "Custom Description Override",
                "Last Synced (SAST)",
            ]],
        )
        print("Created 'Playlists' worksheet for automated YouTube playlist SEO & episode tracking.")
        return ws


def read_playlist_sheet_row(pl_ws, category_name):
    """Return (row_index, custom_override_text, saved_synced_desc) for category_name in 'Playlists'."""
    rows = sheets_call_with_retry(pl_ws.get_all_values)
    target = str(category_name or "").strip().casefold()
    for idx, row in enumerate(rows[1:], start=2):
        if row and str(row[0]).strip().casefold() == target:
            synced_desc = str(row[3]).strip() if len(row) > 3 else ""
            custom_desc = str(row[4]).strip() if len(row) > 4 else ""
            return idx, custom_desc, synced_desc
    return None, "", ""


def upsert_playlist_sheet_row(pl_ws, row_idx, category_name, playlist_id, synced_description):
    """Insert or update a category's metadata row in the 'Playlists' worksheet."""
    pl_url = f"https://www.youtube.com/playlist?list={playlist_id}"
    now_sast = datetime.now(SAST_TZ).isoformat(timespec="seconds")
    if row_idx:
        sheets_call_with_retry(
            pl_ws.update,
            f"B{row_idx}:D{row_idx}",
            [[playlist_id, pl_url, synced_description]],
        )
        sheets_call_with_retry(
            pl_ws.update,
            f"F{row_idx}:F{row_idx}",
            [[now_sast]],
        )
    else:
        sheets_call_with_retry(
            pl_ws.append_row,
            [category_name, playlist_id, pl_url, synced_description, "", now_sast],
            value_input_option="USER_ENTERED",
        )


def collect_category_devotionals(category_name, max_items=12):
    """Gather all Published / Pending-Review full-length studies in category_name from Sheet1."""
    target = str(category_name or "").strip().casefold()
    matches = []
    for row_idx, rec in enumerate(sheets_drive.records, start=2):
        rec_cat = str(sheets_drive.value_from_row(rec, "Category")).strip().casefold()
        if rec_cat != target:
            continue
        fmt = str(sheets_drive.value_from_row(rec, "Video Format", default="Devotional")).strip().casefold()
        if "short" in fmt:
            continue
        status = str(sheets_drive.value_from_row(rec, "Video Status")).strip().casefold()
        if status not in ("published", "pending review", "review", "approved", "scheduled"):
            continue
        title = str(sheets_drive.value_from_row(rec, "Title")).strip()
        scripture = str(sheets_drive.value_from_row(rec, "Scripture")).strip()
        summary = str(sheets_drive.value_from_row(rec, "Summary")).strip()
        sched = str(sheets_drive.value_from_row(rec, "Scheduled Date")).strip()
        if title:
            matches.append((sched, row_idx, title, scripture, summary))

    matches.sort(key=lambda item: (item[0], item[1]))
    return matches[:max_items]


def build_playlist_seo_overview(category_name, playlist_title, category_studies):
    """Generate a rich 2-paragraph SEO overview for a YouTube playlist series via Gemini (with fallback)."""
    sample_topics = "\n".join(
        f"- {title} ({scripture}): {summary[:140]}"
        for _, _, title, scripture, summary in category_studies[:6]
    ) or f"- Verse-by-verse Christian Bible studies exploring {playlist_title}."

    seo_prompt = f"""
You are a reverent, Christ-centred Bible teacher and YouTube SEO strategist writing the official description for a YouTube Bible study playlist series.

Playlist Series Title: {playlist_title}
Category: {category_name}
Featured Studies in Series:
{sample_topics}

Requirements:
- Write 2 warm, search-friendly paragraphs (120 to 170 words total) explaining the spiritual struggle this series answers, the biblical themes and Scriptures explored, and what viewers will gain by watching the series in order.
- Use natural search phrases people type into YouTube (e.g., verse-by-verse Bible study, Christian devotional, spiritual growth, Scripture teaching).
- End the second paragraph with a warm invitation to subscribe and watch the playlist in order.
- Plain text only (no Markdown, no HTML, no bullet lists, no hashtags).

Return only valid JSON:
{{
  "playlist_overview": "Paragraph 1...\\n\\nParagraph 2..."
}}
"""
    try:
        resp = generate_with_fallback(seo_prompt, max_attempts=3)
        data = parse_json_response(resp.text)
        overview = str(data.get("playlist_overview") or "").strip()
        if len(overview) >= 60:
            return overview
    except Exception as exc:
        print(f"WARNING: Gemini playlist SEO description generation failed ({exc}); using fallback.")

    return (
        f"Welcome to the {playlist_title} Bible study series—a verse-by-verse devotional journey designed to strengthen your walk with Christ and deepen your understanding of God's Word. "
        f"Each study unpacks practical, Christ-centred truth from Scripture to bring clarity, peace, and spiritual maturity into your daily life.\n\n"
        f"Watch these teachings in order to build a strong biblical foundation, and subscribe so you never miss the next study in this series."
    )


def ensure_playlist_details(playlist_id, playlist_title, category_name):
    """
    Ensure the YouTube playlist has a complete, SEO-rich description and dynamic
    '📖 Studies in This Series' episode catalog via youtube.playlists().update,
    respecting any manual 'Custom Description Override' entered in the 'Playlists' tab.
    """
    if not playlist_id or not category_name:
        return

    try:
        pl_resp = youtube.playlists().list(part="snippet,status", id=playlist_id).execute()
        items = pl_resp.get("items", [])
        if not items:
            return
        pl_item = items[0]
        snippet = pl_item.get("snippet", {})
        status_obj = pl_item.get("status", {})
        live_title = str(snippet.get("title") or playlist_title or category_name).strip()
        live_desc = str(snippet.get("description") or "").strip()
        privacy_status = str(status_obj.get("privacyStatus") or "public").strip()

        pl_ws = get_or_create_playlists_sheet()
        sheet_row_idx, custom_override, saved_synced_desc = read_playlist_sheet_row(pl_ws, category_name)

        if custom_override:
            final_description = custom_override
        else:
            category_studies = collect_category_devotionals(category_name, max_items=12)
            if "📖 Studies in This Series:" in live_desc:
                narrative_overview = live_desc.split("📖 Studies in This Series:")[0].strip()
            elif (
                live_desc
                and len(live_desc) >= 90
                and not live_desc.lower().startswith("daily verse-by-verse bible studies and devotionals in ")
            ):
                narrative_overview = live_desc
            else:
                narrative_overview = build_playlist_seo_overview(category_name, live_title, category_studies)

            if category_studies:
                episode_lines = ["📖 Studies in This Series:"]
                for ep_idx, (_, _, ep_title, ep_scripture, _) in enumerate(category_studies, start=1):
                    verse_suffix = f" ({ep_scripture})" if ep_scripture else ""
                    episode_lines.append(f"{ep_idx}. {ep_title}{verse_suffix}")
                final_description = f"{narrative_overview}\n\n" + "\n".join(episode_lines)
            else:
                final_description = narrative_overview

        final_description = final_description[:4900].strip()

        if final_description != live_desc:
            youtube.playlists().update(
                part="snippet,status",
                body={
                    "id": playlist_id,
                    "snippet": {
                        "title": live_title,
                        "description": final_description,
                        "defaultLanguage": snippet.get("defaultLanguage") or "en",
                    },
                    "status": {
                        "privacyStatus": privacy_status,
                    },
                },
            ).execute()
            print(f"Updated YouTube playlist '{live_title}' ({playlist_id}) SEO description & episode list.")

        if final_description != saved_synced_desc or sheet_row_idx is None:
            upsert_playlist_sheet_row(pl_ws, sheet_row_idx, category_name, playlist_id, final_description)

    except Exception as exc:
        print(f"WARNING: Could not update playlist details for '{category_name}' ({playlist_id}): {exc}")


def resolve_playlist_for_category(category_name, auto_create=True):
    """
    Resolve a Sheet Category (Column C) to (playlist_id, playlist_title, was_newly_created).
    """
    global _CHANNEL_PLAYLIST_CACHE

    cat_raw = str(category_name or "").strip()
    if not cat_raw:
        return None, None, False

    cat_key = cat_raw.casefold()
    if cat_key in CATEGORY_PLAYLIST_IDS:
        return CATEGORY_PLAYLIST_IDS[cat_key], cat_raw, False

    try:
        if _CHANNEL_PLAYLIST_CACHE is None:
            channel_playlists = []
            page_token = None
            while True:
                resp = youtube.playlists().list(
                    part="snippet",
                    mine=True,
                    maxResults=50,
                    pageToken=page_token,
                ).execute()
                for item in resp.get("items", []):
                    pl_id = item.get("id", "")
                    pl_title = str(item.get("snippet", {}).get("title", "")).strip()
                    if pl_id and pl_title:
                        channel_playlists.append((pl_id, pl_title))
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
            _CHANNEL_PLAYLIST_CACHE = channel_playlists

        for pl_id, pl_title in _CHANNEL_PLAYLIST_CACHE:
            if pl_title.casefold() == cat_key:
                return pl_id, pl_title, False

        for pl_id, pl_title in _CHANNEL_PLAYLIST_CACHE:
            pl_lower = pl_title.casefold()
            if cat_key in pl_lower or pl_lower in cat_key:
                return pl_id, pl_title, False

        cat_tokens = {w for w in re.findall(r"[a-z0-9]+", cat_key) if len(w) >= 4}
        if cat_tokens:
            for pl_id, pl_title in _CHANNEL_PLAYLIST_CACHE:
                pl_tokens = {w for w in re.findall(r"[a-z0-9]+", pl_title.casefold()) if len(w) >= 4}
                if cat_tokens & pl_tokens:
                    return pl_id, pl_title, False

        if auto_create:
            new_title = cat_raw[:150]
            print(f"Creating new Public YouTube playlist '{new_title}' for category '{cat_raw}'...")
            created = youtube.playlists().insert(
                part="snippet,status",
                body={
                    "snippet": {
                        "title": new_title,
                        "description": f"Daily verse-by-verse Bible studies and devotionals in {new_title}.",
                        "defaultLanguage": "en",
                    },
                    "status": {
                        "privacyStatus": "public",
                    },
                },
            ).execute()
            new_pl_id = created.get("id", "")
            if new_pl_id:
                _CHANNEL_PLAYLIST_CACHE.append((new_pl_id, new_title))
                CATEGORY_PLAYLIST_IDS[cat_key] = new_pl_id
                print(f"Created Public YouTube playlist '{new_title}' ({new_pl_id}); waiting 4s for indexing...")
                time.sleep(4)
                return new_pl_id, new_title, True

    except Exception as exc:
        print(f"WARNING: Could not resolve/create YouTube playlist for category '{cat_raw}': {exc}")

    return None, None, False


def assign_video_to_category_playlist(video_id, category_name):
    """Insert video_id into the YouTube playlist matching category_name, enrich its SEO details, and return a status string."""
    cat_clean = str(category_name or "").strip()
    if not video_id or not cat_clean:
        return "Skipped (No Category)"

    playlist_id, playlist_title, was_newly_created = resolve_playlist_for_category(cat_clean, auto_create=True)
    if not playlist_id:
        print(f"Could not resolve or create YouTube playlist for category '{cat_clean}'; skipping playlist routing.")
        return f"Unmatched ({cat_clean})"

    ensure_playlist_details(playlist_id, playlist_title, cat_clean)
    new_series_tag = " [NEW SERIES — Enable Official Series in YouTube]" if was_newly_created else ""

    last_err = ""
    for attempt in range(1, 4):
        try:
            youtube.playlistItems().insert(
                part="snippet",
                body={
                    "snippet": {
                        "playlistId": playlist_id,
                        "resourceId": {
                            "kind": "youtube#video",
                            "videoId": video_id,
                        },
                    }
                },
            ).execute()
            print(f"Added video {video_id} to YouTube playlist '{playlist_title}' ({playlist_id}).")
            return f"Added: {playlist_title}{new_series_tag}"
        except HttpError as exc:
            err_str = str(exc)
            if exc.resp.status == 409 or "playlistContainsDuplicate" in err_str:
                print(f"Video {video_id} is already in playlist '{playlist_title}'.")
                return f"Added: {playlist_title}{new_series_tag}"
            last_err = err_str
            if attempt < 3 and exc.resp.status in (404, 500, 503):
                wait_s = attempt * 4
                print(f"Playlist not ready yet (attempt {attempt}/3); retrying in {wait_s}s...")
                time.sleep(wait_s)
                continue
            break
        except Exception as exc:
            last_err = str(exc)
            if attempt < 3:
                time.sleep(attempt * 4)
                continue
            break

    print(f"WARNING: Failed to add video {video_id} to playlist '{playlist_title}': {last_err[:160]}")
    return f"Failed: {last_err[:100]}"


# --- HTML GMAIL REVIEW ALERT ---
def send_review_notification(
    row_idx,
    study_title,
    youtube_url,
    scheduled_sast="",
    social_post="",
    comment_status="",
    playlist_status="",
    is_short_video=False,
    parent_study_url="",
    parent_study_title="",
    alt_title="",
    alt_thumbnail_hook="",
    raise_on_missing_secrets=False,
):
    """Send an HTML Gmail review alert with clickable video preview, Studio Related-Video helper for Shorts, 1-Click Comment Pinning, A/B Title & Hook Variant B, and Approve/Reject buttons."""
    video_id = youtube_video_id(youtube_url)
    thumb_url = f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg" if video_id else ""
    studio_edit_url = f"https://studio.youtube.com/video/{video_id}/edit" if video_id else ""
    comment_id = extract_comment_id_from_status(comment_status)
    pin_comment_url = (
        f"https://www.youtube.com/watch?v={video_id}&lc={comment_id}"
        if (video_id and comment_id)
        else ""
    )
    parent_vid = youtube_video_id(parent_study_url) if parent_study_url else ""
    base_url = REVIEW_WEBAPP_URL.rstrip("?")
    separator = "&" if "?" in base_url else "?"
    approve_link = f"{base_url}{separator}row={row_idx}&action=approve" if base_url else youtube_url
    reject_link = f"{base_url}{separator}row={row_idx}&action=reject" if base_url else youtube_url

    print(f"Approve link: {approve_link}")

    if not (NOTIFY_EMAIL and SMTP_USER and SMTP_PASS):
        msg = "SMTP secrets (NOTIFY_EMAIL, SMTP_USER, SMTP_PASS) not configured."
        if raise_on_missing_secrets:
            raise RuntimeError(msg)
        print(f"{msg} Skipping email notification.")
        return

    safe_title = html.escape(study_title)
    safe_playlist = html.escape(playlist_status) if playlist_status else ""
    safe_social = html.escape(social_post.strip()).replace("\n", "<br>") if social_post.strip() else ""
    safe_comment_badge = (
        f" &bull; YouTube Comment: {html.escape(comment_status)}"
        if comment_status
        else ""
    )

    plain_playlist_line = f"Playlist: {playlist_status}\n" if playlist_status else ""
    plain_related_section = ""
    related_video_block = ""
    if is_short_video and parent_study_url and studio_edit_url:
        display_parent = parent_study_title or "Full Bible Study"
        safe_parent_title = html.escape(display_parent)
        safe_parent_id = html.escape(parent_vid or parent_study_url)
        plain_related_section = (
            f"\nShorts Related Video Button (YouTube Studio — API not yet supported):\n"
            f"Open Short in Studio: {studio_edit_url}\n"
            f"Select Related video: {display_parent} ({parent_vid or parent_study_url})\n"
        )
        related_video_block = f"""
        <div style="margin-top:18px;background:#172554;border:1px solid #3b82f6;border-radius:10px;padding:14px;">
          <div style="font-size:11px;color:#93c5fd;font-weight:bold;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:6px;">
            🔗 Shorts Player Related Video Button (1-Click Setup)
          </div>
          <p style="color:#e2e8f0;font-size:13px;line-height:1.5;margin:0 0 10px;">
            YouTube disables clickable links in Shorts descriptions. Attach the clickable player button to:<br>
            <strong style="color:#fef08a;">{safe_parent_title}</strong>
            <span style="color:#94a3b8;font-size:12px;"> (ID: {safe_parent_id})</span>
          </p>
          <a href="{studio_edit_url}" target="_blank"
             style="display:inline-block;background:#2563eb;color:#ffffff;text-decoration:none;padding:10px 14px;border-radius:8px;font-weight:bold;font-size:13px;">
            Open Short in YouTube Studio &rarr; Set Related Video
          </a>
        </div>
        """

    plain_pin_section = (
        f"\nPin Question-First Comment (1-Click Highlighted Link):\n{pin_comment_url}\n"
        if pin_comment_url
        else ""
    )
    pin_comment_block = (
        f"""
        <div style="margin-top:14px;background:#1e1b4b;border:1px solid #818cf8;border-radius:10px;padding:14px;">
          <div style="font-size:11px;color:#c7d2fe;font-weight:bold;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:6px;">
            📌 Pin Question-First Comment (1-Click Setup)
          </div>
          <p style="color:#e2e8f0;font-size:13px;line-height:1.5;margin:0 0 10px;">
            Your Question-First comment and author reply seed are live. Open the highlighted comment and click <strong>&#8942; &rarr; Pin</strong> so it stays locked at the top:
          </p>
          <a href="{pin_comment_url}" target="_blank"
             style="display:inline-block;background:#4f46e5;color:#ffffff;text-decoration:none;padding:10px 14px;border-radius:8px;font-weight:bold;font-size:13px;">
            Open Highlighted Comment &rarr; Pin to Top
          </a>
        </div>
        """
        if pin_comment_url
        else ""
    )

    plain_ab_section = ""
    ab_variant_block = ""
    if alt_title or alt_thumbnail_hook:
        safe_alt_title = html.escape(alt_title) if alt_title else "N/A"
        safe_alt_hook = html.escape(alt_thumbnail_hook) if alt_thumbnail_hook else "N/A"
        plain_ab_section = (
            f"\nTitle & Thumbnail A/B Variant B (Saved in Sheet1):\n"
            f"Alt Title: {alt_title}\n"
            f"Alt Thumbnail Hook: {alt_thumbnail_hook}\n"
        )
        ab_variant_block = f"""
        <div style="margin-top:14px;background:#291d0e;border:1px solid #f59e0b;border-radius:10px;padding:14px;">
          <div style="font-size:11px;color:#fcd34d;font-weight:bold;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:6px;">
            🧪 Title &amp; Thumbnail A/B Variant B (Saved in Sheet1)
          </div>
          <p style="color:#fef3c7;font-size:13px;line-height:1.5;margin:0;">
            <strong>Alt Title:</strong> {safe_alt_title}<br>
            <strong>Alt Thumbnail Hook:</strong> <span style="font-family:monospace;background:#451a03;padding:2px 6px;border-radius:4px;">{safe_alt_hook}</span>
          </p>
        </div>
        """

    plain_social_section = (
        f"\n4. Suggested Social Post (YouTube Comment: {comment_status or 'Saved in Sheet'}):\n{social_post.strip()}\n"
        if social_post.strip()
        else ""
    )

    message = EmailMessage()
    message["Subject"] = f"🎬 Review Ready: {study_title} (Row {row_idx})"
    message["From"] = SMTP_USER
    message["To"] = NOTIFY_EMAIL
    message.set_content(
        f"Your Bible study video '{study_title}' (row {row_idx}) has been uploaded as Unlisted.\n"
        f"Publish Mode: Goes Public immediately upon approval\n"
        f"{plain_playlist_line}\n"
        f"1. Watch Video on YouTube:\n{youtube_url}\n\n"
        f"2. Approve & Publish Now:\n{approve_link}\n\n"
        f"3. Reject:\n{reject_link}\n"
        f"{plain_related_section}"
        f"{plain_pin_section}"
        f"{plain_ab_section}"
        f"{plain_social_section}"
    )

    playlist_meta_line = (
        f'<p style="color:#cbd5e1;font-size:13px;margin:0 0 14px;">'
        f'<strong>Playlist Routing:</strong> {safe_playlist}</p>'
        if safe_playlist
        else ""
    )

    thumb_block = (
        f'<a href="{youtube_url}" target="_blank" style="display:block;margin:18px 0;text-decoration:none;">'
        f'<img src="{thumb_url}" alt="Watch Preview on YouTube" '
        f'style="width:100%;border-radius:10px 10px 0 0;border:1px solid #334155;border-bottom:none;display:block;">'
        f'<div style="background:#dc2626;color:#ffffff;text-align:center;padding:11px;border-radius:0 0 10px 10px;'
        f'font-weight:bold;font-size:14px;">▶ Click to Watch Video on YouTube</div></a>'
        if thumb_url
        else f'<p><a href="{youtube_url}" target="_blank" style="color:#38bdf8;font-weight:bold;">▶ Watch Video on YouTube</a></p>'
    )

    social_block = (
        f"""
        <div style="margin-top:22px;background:#1e293b;border:1px solid #334155;border-radius:10px;padding:14px;">
          <div style="font-size:11px;color:#38bdf8;font-weight:bold;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:8px;">
            ✍️ Thought-Provoking Post{safe_comment_badge}
          </div>
          <div style="color:#e2e8f0;font-size:13px;line-height:1.55;">
            {safe_social}
          </div>
        </div>
        """
        if safe_social
        else ""
    )

    html_body = f"""
    <div style="font-family:'Segoe UI',Arial,sans-serif;background:#0f172a;color:#f8fafc;padding:24px;border-radius:14px;max-width:560px;margin:0 auto;">
      <div style="font-size:12px;color:#38bdf8;font-weight:bold;text-transform:uppercase;letter-spacing:0.5px;">
        Row {row_idx} &bull; Approval Required
      </div>
      <h2 style="color:#f4ead4;margin:8px 0 10px;font-size:21px;">{safe_title}</h2>
      <p style="color:#cbd5e1;font-size:14px;margin:0 0 8px;">
        <strong>Publish Mode:</strong> Goes Public immediately upon approval
      </p>
      {playlist_meta_line}

      {thumb_block}

      <table width="100%" cellpadding="0" cellspacing="0" style="margin-top:20px;">
        <tr>
          <td width="48%" align="center" style="padding-right:6px;">
            <a href="{approve_link}" target="_blank"
               style="display:block;background:#16a34a;color:#ffffff;text-decoration:none;padding:14px 12px;border-radius:8px;font-weight:bold;font-size:15px;">
              &#9989; Approve &amp; Publish Now
            </a>
          </td>
          <td width="48%" align="center" style="padding-left:6px;">
            <a href="{reject_link}" target="_blank"
               style="display:block;background:#dc2626;color:#ffffff;text-decoration:none;padding:14px 12px;border-radius:8px;font-weight:bold;font-size:15px;">
              &#10060; Reject
            </a>
          </td>
        </tr>
      </table>

      {related_video_block}
      {pin_comment_block}
      {ab_variant_block}
      {social_block}
    </div>
    """
    message.add_alternative(html_body, subtype="html")

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.login(SMTP_USER, SMTP_PASS)
        smtp.send_message(message)
    print(f"HTML review notification sent to {NOTIFY_EMAIL}.")
