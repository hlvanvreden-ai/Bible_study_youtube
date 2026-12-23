import asyncio
import functools
import html
import io
import json
import os
import re
import sys
import time
import textwrap
import smtplib
import uuid
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
from urllib.parse import urlparse, parse_qs

import gspread
import edge_tts
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps
from google import genai
from google.genai import types
from google.oauth2.service_account import Credentials as ServiceAccountCredentials
from google.oauth2.credentials import Credentials as UserCredentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
from moviepy.editor import (
    AudioFileClip,
    CompositeAudioClip,
    CompositeVideoClip,
    ImageClip,
    VideoClip,
    concatenate_videoclips,
)
from moviepy.audio.fx.all import audio_loop, audio_fadein, audio_fadeout


# GitHub Actions logs should appear immediately.
print = functools.partial(print, flush=True)

# --- 1. LOAD ENVIRONMENT SECRETS ---
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
SERVICE_ACCOUNT_INFO = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
YOUTUBE_TOKEN_INFO = json.loads(os.environ["YOUTUBE_TOKEN_JSON"])

REVIEW_WEBAPP_URL = os.environ.get("REVIEW_WEBAPP_URL", "").strip()
NOTIFY_EMAIL = os.environ.get("NOTIFY_EMAIL", "").strip()
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").strip()
DISPATCH_ACTION = os.environ.get("DISPATCH_ACTION", "").strip()

BG_FOLDER_NAME = os.environ.get("BG_FOLDER_NAME", "Bible Study Backgrounds").strip()
MUSIC_FOLDER_NAME = os.environ.get("MUSIC_FOLDER_NAME", "Bible Study Soundtracks").strip()

# Optional explicit mapping of Sheet Category (Column C) -> YouTube Playlist ID.
# Can be populated here or via GitHub Secret YOUTUBE_PLAYLIST_MAP_JSON='{"Word Studies": "PL..."}'.
# Any category not listed here is automatically matched or created as a Public playlist on your channel.
CATEGORY_PLAYLIST_IDS = {
    # "word studies": "PLxxxxxxxxxxxxxxxx",
    # "theology & covenant": "PLxxxxxxxxxxxxxxxx",
    # "psalms & prayer": "PLxxxxxxxxxxxxxxxx",
    # "spiritual warfare": "PLxxxxxxxxxxxxxxxx",
}
_env_playlist_map = os.environ.get("YOUTUBE_PLAYLIST_MAP_JSON", "").strip()
if _env_playlist_map:
    try:
        for _k, _v in json.loads(_env_playlist_map).items():
            if str(_k).strip() and str(_v).strip():
                CATEGORY_PLAYLIST_IDS[str(_k).strip().casefold()] = str(_v).strip()
    except Exception as _exc:
        print(f"WARNING: Could not parse YOUTUBE_PLAYLIST_MAP_JSON: {_exc}")

_CHANNEL_PLAYLIST_CACHE = None

SAST_TZ = timezone(timedelta(hours=2))
MODEL_NAMES = [
    name.strip()
    for name in os.environ.get(
        "GEMINI_MODEL_FALLBACKS",
        "gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-3.1-flash,gemini-3.5-flash",
    ).split(",")
    if name.strip()
]
if not MODEL_NAMES:
    raise RuntimeError("GEMINI_MODEL_FALLBACKS contains no model names.")


def format_iso_to_sast(raw_iso_str, fallback_iso=""):
    """Convert a YouTube ISO-8601 timestamp into SAST (+02:00) string."""
    value = str(raw_iso_str or "").strip()
    if not value:
        return fallback_iso
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=SAST_TZ)
        return parsed.astimezone(SAST_TZ).isoformat(timespec="seconds")
    except ValueError:
        return fallback_iso or value


def youtube_video_id(url):
    """Extract a YouTube video ID from common watch, short and shorts URLs."""
    value = str(url or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()

    if host in ("youtu.be", "www.youtu.be"):
        return parsed.path.strip("/").split("/")[0]
    if host.endswith("youtube.com"):
        if parsed.path == "/watch":
            return parse_qs(parsed.query).get("v", [""])[0]
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live"):
            return parts[1]
    # Also allow a bare video ID.
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return value
    return ""


def extract_first_youtube_url(*texts):
    """Find the first YouTube URL embedded in Details or Creative Brief (for Micro-Seed Shorts)."""
    pattern = re.compile(
        r"https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?[^\s\"'<>]+|shorts/[A-Za-z0-9_-]{11})|youtu\.be/[A-Za-z0-9_-]{11})"
    )
    for text in texts:
        match = pattern.search(str(text or ""))
        if match:
            candidate = match.group(0).rstrip(".,;:!?)]}")
            vid = youtube_video_id(candidate)
            if vid:
                return f"https://www.youtube.com/watch?v={vid}"
    return ""


def extract_comment_id_from_status(comment_status):
    """Extract the YouTube top-level comment ID stored in Comment Status ('... (ID:<id>)')."""
    match = re.search(r"\bID:([A-Za-z0-9_-]+)", str(comment_status or ""))
    return match.group(1) if match else ""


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


# --- 2. CONNECT TO GOOGLE SHEETS, DRIVE AND YOUTUBE ---
SHEETS_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
sheets_creds = ServiceAccountCredentials.from_service_account_info(
    SERVICE_ACCOUNT_INFO, scopes=SHEETS_SCOPES
)
gc = gspread.authorize(sheets_creds)
spreadsheet = gc.open("Bible study list")
sheet = spreadsheet.sheet1


def sheets_call_with_retry(fn, *args, **kwargs):
    """Retry Google Sheets API calls on 429 quota or transient 5xx errors."""
    for attempt in range(1, 7):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            msg = str(exc)
            if any(code in msg for code in ("429", "Quota exceeded", "500", "502", "503", "504")):
                delay = min(15 * attempt, 75)
                print(f"Sheets API rate/server limit ({msg[:120]}); retrying in {delay}s (attempt {attempt}/6)...")
                time.sleep(delay)
                continue
            raise
    return fn(*args, **kwargs)


# Ensure operational columns exist without changing existing column order.
headers = sheets_call_with_retry(sheet.row_values, 1)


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
drive_service = build("drive", "v3", credentials=sheets_creds)
yt_creds = UserCredentials.from_authorized_user_info(YOUTUBE_TOKEN_INFO)
youtube = build("youtube", "v3", credentials=yt_creds)
client = genai.Client(api_key=GEMINI_API_KEY)


DEFAULT_TAG_LIBRARY = [
    ("Voice", "The Unseen & Consciousness"),
    ("Supernatural", "The Unseen & Consciousness"),
    ("The Unseen Things", "The Unseen & Consciousness"),
    ("Unseen Realm", "The Unseen & Consciousness"),
    ("Invisible World", "The Unseen & Consciousness"),
    ("Higher Consciousness", "The Unseen & Consciousness"),
    ("Spiritual Awakening", "The Unseen & Consciousness"),
    ("Spiritual Realm", "The Unseen & Consciousness"),
    ("Beyond The Physical", "The Unseen & Consciousness"),
    ("Truth vs Deception", "The Unseen & Consciousness"),
    ("Discernment", "The Unseen & Consciousness"),
    ("Inner Voice", "The Unseen & Consciousness"),
    ("Inner Peace", "Mindset, Peace & Mental Clarity"),
    ("Quiet The Mind", "Mindset, Peace & Mental Clarity"),
    ("Overthinking", "Mindset, Peace & Mental Clarity"),
    ("Mental Clarity", "Mindset, Peace & Mental Clarity"),
    ("Emotional Maturity", "Mindset, Peace & Mental Clarity"),
    ("Self Control", "Mindset, Peace & Mental Clarity"),
    ("Breaking Anxiety", "Mindset, Peace & Mental Clarity"),
    ("Calm In Chaos", "Mindset, Peace & Mental Clarity"),
    ("Stillness", "Mindset, Peace & Mental Clarity"),
    ("Peace Of Mind", "Mindset, Peace & Mental Clarity"),
    ("Mindset Shift", "Mindset, Peace & Mental Clarity"),
    ("Renewing Your Mind", "Mindset, Peace & Mental Clarity"),
    ("Inner Healing", "Identity, Healing & Transformation"),
    ("Personal Transformation", "Identity, Healing & Transformation"),
    ("Finding Purpose", "Identity, Healing & Transformation"),
    ("True Identity", "Identity, Healing & Transformation"),
    ("Letting Go", "Identity, Healing & Transformation"),
    ("Breaking Free", "Identity, Healing & Transformation"),
    ("Overcoming Fear", "Identity, Healing & Transformation"),
    ("Spiritual Growth", "Identity, Healing & Transformation"),
    ("Higher Purpose", "Identity, Healing & Transformation"),
    ("Deep Wisdom", "Identity, Healing & Transformation"),
    ("Living Water", "Identity, Healing & Transformation"),
    ("Light In Darkness", "Identity, Healing & Transformation"),
]

_TAG_LIBRARY_CACHE = None


def load_tag_library():
    """
    Load the approved discovery tag database from the 'TagLibrary' worksheet
    (Column A: Tag, Column B: Theme / Category), falling back to DEFAULT_TAG_LIBRARY
    if the sheet tab does not exist or has no rows yet.
    Returns a list of (canonical_tag, theme_str) tuples.
    """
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
    """
    Match Gemini's selected tags strictly against the 'TagLibrary' database (preserving
    exact canonical spelling), fill any remaining slots by keyword relevance against
    the study text, and enforce YouTube's 500-character combined tag limit.
    """
    library = load_tag_library()
    canonical_by_fold = {tag.casefold(): tag for tag, _ in library}

    chosen = []
    seen = set()

    def try_add(candidate):
        key = str(candidate or "").strip().casefold()
        if not key or key in seen or key not in canonical_by_fold:
            return False
        canonical = canonical_by_fold[key]
        # Account for YouTube's comma/quote overhead per tag
        current_chars = sum(len(t) + 2 for t in chosen)
        if current_chars + len(canonical) + 2 > max_total_chars:
            return False
        seen.add(key)
        chosen.append(canonical)
        return True

    # 1. Prioritize Gemini's semantic picks that exist in TagLibrary
    if isinstance(raw_selected_tags, list):
        for item in raw_selected_tags:
            if len(chosen) >= max_tags:
                break
            try_add(item)

    # 2. Score remaining TagLibrary entries by overlap with study title/summary/details/theme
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


def discover_available_flash_models():
    discovered = []
    try:
        for model in client.models.list():
            name = getattr(model, "name", "") or ""
            methods = getattr(model, "supported_actions", None) or getattr(
                model, "supported_generation_methods", None
            ) or []
            if methods and "generateContent" not in methods:
                continue
            clean_name = name.removeprefix("models/")
            if "flash" in clean_name.lower() and "image" not in clean_name.lower() and "audio" not in clean_name.lower():
                discovered.append(clean_name)
    except Exception as exc:
        print(f"Warning: could not list Gemini models dynamically: {exc}")
    return discovered


def generate_with_fallback(prompt_text, max_attempts=10):
    candidates = list(dict.fromkeys(MODEL_NAMES))
    last_error = None
    discovered_checked = False
    attempt = 0

    while attempt < max_attempts:
        if not candidates and not discovered_checked:
            discovered_checked = True
            discovered = discover_available_flash_models()
            if discovered:
                print(f"Discovered available Gemini models: {discovered}")
                candidates.extend(discovered)
        if not candidates:
            break

        model_name = candidates.pop(0)
        attempt += 1
        try:
            print(f"Calling Gemini ({model_name}), attempt {attempt}...")
            result = client.models.generate_content(
                model=model_name,
                contents=prompt_text,
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
            if not getattr(result, "text", None):
                raise RuntimeError(f"{model_name} returned an empty response.")
            return result
        except Exception as exc:
            last_error = exc
            message = str(exc)
            print(f"Gemini attempt {attempt} ({model_name}) failed: {message}")
            if "404" in message or "NOT_FOUND" in message:
                continue
            if any(code in message for code in (
                "503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED",
                "500", "INTERNAL", "502", "BAD_GATEWAY",
            )):
                delay = min(5 * (2 ** min(attempt - 1, 4)), 60)
                print(f"Temporary Gemini error; waiting {delay}s before retry.")
                time.sleep(delay)
                candidates.append(model_name)
                continue
            raise
    raise RuntimeError(f"Gemini failed after {attempt} attempts. Last error: {last_error}")


def parse_json_response(raw_text):
    text = str(raw_text or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.endswith("```"):
            text = text[:-3].strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()
    return json.loads(text)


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


def find_parent_study_title(parent_url):
    """Resolve a parent devotional's title from Sheet1 (or YouTube fallback) for Related Video guidance."""
    parent_vid = youtube_video_id(parent_url)
    if not parent_vid:
        return ""
    for rec in records:
        rec_vid = youtube_video_id(value_from_row(rec, "YouTube URL"))
        if rec_vid and rec_vid == parent_vid:
            title = str(value_from_row(rec, "Title")).strip()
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

    for row_idx, rec in enumerate(records, start=2):
        if row_idx == current_row_number:
            continue
        fmt = str(value_from_row(rec, "Video Format", default="Devotional")).strip().casefold()
        if "short" in fmt:
            continue
        url = str(value_from_row(rec, "YouTube URL")).strip()
        vid = youtube_video_id(url)
        if not vid or (exclude_video_id and vid == exclude_video_id):
            continue

        status = str(value_from_row(rec, "Video Status")).strip().casefold()
        if status not in ("published", "pending review", "review", "approved", "scheduled"):
            continue

        title = str(value_from_row(rec, "Title")).strip() or "Related Bible Study"
        sched = str(value_from_row(rec, "Scheduled Date")).strip()
        rec_cat = str(value_from_row(rec, "Category")).strip().casefold()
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
    """Gather all Published / Pending-Review full-length Devotionals in category_name from Sheet1."""
    target = str(category_name or "").strip().casefold()
    matches = []
    for row_idx, rec in enumerate(records, start=2):
        rec_cat = str(value_from_row(rec, "Category")).strip().casefold()
        if rec_cat != target:
            continue
        fmt = str(value_from_row(rec, "Video Format", default="Devotional")).strip().casefold()
        if "short" in fmt:
            continue
        status = str(value_from_row(rec, "Video Status")).strip().casefold()
        if status not in ("published", "pending review", "review", "approved", "scheduled"):
            continue
        title = str(value_from_row(rec, "Title")).strip()
        scripture = str(value_from_row(rec, "Scripture")).strip()
        summary = str(value_from_row(rec, "Summary")).strip()
        sched = str(value_from_row(rec, "Scheduled Date")).strip()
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
            # Reuse the existing narrative overview if already enriched; otherwise generate via Gemini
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

        # YouTube playlist descriptions allow up to 5,000 characters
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
    1. Checks explicit CATEGORY_PLAYLIST_IDS map (case-insensitive).
    2. Matches existing playlists on the authenticated YouTube channel.
    3. If not found and auto_create=True, automatically creates a new Public playlist
       titled after category_name and caches its ID.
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


def value_from_row(row, *possible_names, default=""):
    """Case-insensitive spreadsheet field lookup."""
    lowered = {str(key).strip().casefold(): value for key, value in row.items()}
    for name in possible_names:
        key = name.strip().casefold()
        if key in lowered and lowered[key] is not None:
            return lowered[key]
    return default


# --- ENHANCEMENT #2 & #5: TWO-ANGLE AUTOMATED SHORTS SPINOFF ("MICRO-SEED") ---
def _parse_sast_datetime(raw_str):
    value = str(raw_str or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=SAST_TZ)
        return parsed.astimezone(SAST_TZ)
    except ValueError:
        return None


def find_next_afternoon_sast_slot(parent_scheduled_iso, existing_records, min_days_ahead=1):
    """Find the next open 14:00:00+02:00 afternoon slot at least min_days_ahead after parent_scheduled_iso."""
    now_sast = datetime.now(SAST_TZ)
    parent_dt = _parse_sast_datetime(parent_scheduled_iso)
    base_dt = parent_dt if (parent_dt and parent_dt > now_sast) else now_sast

    candidate = (base_dt + timedelta(days=max(1, int(min_days_ahead)))).replace(
        hour=14, minute=0, second=0, microsecond=0
    )
    if candidate <= now_sast + timedelta(minutes=30):
        candidate = (now_sast + timedelta(days=max(1, int(min_days_ahead)))).replace(
            hour=14, minute=0, second=0, microsecond=0
        )

    occupied_afternoon_dates = set()
    for rec in existing_records:
        existing_dt = _parse_sast_datetime(value_from_row(rec, "Scheduled Date"))
        if existing_dt and existing_dt.hour >= 12:
            occupied_afternoon_dates.add(existing_dt.date())

    for _ in range(90):
        if candidate.date() not in occupied_afternoon_dates:
            break
        candidate += timedelta(days=1)

    return candidate.isoformat(timespec="seconds")


def build_fallback_micro_seeds(title, scripture, summary, details_html, parent_url):
    """Deterministic fallback pair of Micro-Seed Shorts if Gemini extraction is unavailable."""
    plain_details = re.sub(r"<[^>]+>", " ", str(details_html or ""))
    plain_details = re.sub(r"\s+", " ", html.unescape(plain_details)).strip()
    sentences = [s.strip() + "." for s in plain_details.split(".") if s.strip()]
    first_sentence = sentences[0] if sentences else str(summary or title).strip()
    second_sentence = sentences[1] if len(sentences) > 1 else str(summary or title).strip()

    return [
        {
            "angle": "Tension Hook",
            "short_title": f"{title} — Key Tension",
            "short_scripture": scripture,
            "short_summary": first_sentence[:240],
            "short_details": (
                f"<h3>Micro-Seed Focus: The Tension</h3><p>{html.escape(first_sentence)}</p>"
                f"<p>{html.escape(str(summary or '').strip())}</p>"
                f"<p>Watch the full devotional teaching: {html.escape(parent_url)}</p>"
            ),
            "creative_brief": (
                f"45-second Micro-Seed Short (Angle 1: Relatable Tension) distilled from '{title}'. "
                f"Open with the core human struggle and invite viewers to tap the related video link below "
                f"for the full devotional: {parent_url}"
            ),
        },
        {
            "angle": "Word Study & Breakthrough",
            "short_title": f"{title} — Deeper Insight",
            "short_scripture": scripture,
            "short_summary": second_sentence[:240],
            "short_details": (
                f"<h3>Micro-Seed Focus: Deeper Insight</h3><p>{html.escape(second_sentence)}</p>"
                f"<p>{html.escape(str(summary or '').strip())}</p>"
                f"<p>Watch the full devotional teaching: {html.escape(parent_url)}</p>"
            ),
            "creative_brief": (
                f"45-second Micro-Seed Short (Angle 2: Word Study & Breakthrough) distilled from '{title}'. "
                f"Unpack the key biblical breakthrough or Hebrew/Greek insight and invite viewers to tap "
                f"the related video link below for the full devotional: {parent_url}"
            ),
        },
    ]


def create_shorts_spinoff_micro_seed(parent_row_number, parent_row, parent_youtube_url, parent_scheduled_iso):
    """
    Enhancement #2 & #5: Extract TWO distinct 45-second Micro-Seed YouTube Shorts
    from a full Devotional (Angle 1: Tension/Problem Hook for Day +1 afternoon;
    Angle 2: Word Study/Breakthrough for Day +3 afternoon), append both to Sheet1,
    and return a list of (new_row_number, new_row_dict) tuples so Stage 1 can
    immediately render both while the parent Devotional is Unlisted.
    """
    parent_format = str(value_from_row(parent_row, "Video Format", default="Devotional")).strip()
    if "short" in parent_format.casefold():
        print(f"Row {parent_row_number} is already a Short; skipping Micro-Seed spinoff.")
        return []

    existing_spinoff = str(value_from_row(parent_row, "Spinoff Status")).strip()
    if existing_spinoff.casefold().startswith("created"):
        print(f"Row {parent_row_number} already has a Micro-Seed spinoff ({existing_spinoff}); skipping.")
        return []

    parent_id = str(value_from_row(parent_row, "ID")).strip()
    parent_title = str(value_from_row(parent_row, "Title", default="Untitled Study")).strip()
    parent_category = str(value_from_row(parent_row, "Category")).strip()
    parent_scripture = str(value_from_row(parent_row, "Scripture")).strip()
    parent_summary = str(value_from_row(parent_row, "Summary")).strip()
    parent_details = str(value_from_row(parent_row, "Details")).strip()
    parent_theme = str(value_from_row(parent_row, "Visual Theme", default="navy_gold")).strip() or "navy_gold"
    parent_voice = str(value_from_row(parent_row, "Voice Style")).strip()
    parent_mix = str(value_from_row(parent_row, "Mix Level", default="Balanced")).strip() or "Balanced"

    # Guard against duplicate Short rows referencing the same parent study or YouTube URL
    title_needle = parent_title.casefold()
    existing_short_titles = []
    for rec in records:
        rec_fmt = str(value_from_row(rec, "Video Format")).strip().casefold()
        rec_title = str(value_from_row(rec, "Title")).strip()
        rec_details = str(value_from_row(rec, "Details")).strip()
        if "short" in rec_fmt and (
            (title_needle and title_needle in rec_title.casefold())
            or (parent_youtube_url and parent_youtube_url in rec_details)
        ):
            existing_short_titles.append(rec_title)

    if len(existing_short_titles) >= 2:
        status_msg = f"Created ({len(existing_short_titles)} existing Shorts)"
        sheets_call_with_retry(sheet.update_cell, parent_row_number, SPINOFF_STATUS_COL, status_msg)
        parent_row["Spinoff Status"] = status_msg
        print(f"Micro-Seed Shorts already exist for '{parent_title}'; updated Spinoff Status.")
        return []

    print(f"Enhancement #2: Generating 2-Angle Micro-Seed Shorts from Row {parent_row_number} ('{parent_title}')...")
    micro_prompt = f"""
You are a reverent, Christ-centred Bible teacher creating TWO distinct 45-second YouTube Shorts ("Micro-Seeds") from a single full-length devotional.
Each Short must stand alone and approach the study from a completely different angle so viewers who see both get fresh value:
- Short 1 ("Tension Hook"): Focus on the relatable human struggle, emotional weight, or spiritual trap, and point toward the biblical answer.
- Short 2 ("Word Study & Breakthrough"): Unpack a specific Hebrew/Greek word study, biblical paradox, or surprising Kingdom truth from the notes.

Rules:
- Stay 100% faithful to the supplied study's theology and Scripture references. Do not invent verses or outside doctrines.
- Keep each Short punchy, clear, and gripping for vertical mobile viewers (~115-130 words when spoken).
- End each Short's creative_brief with an invitation pointing viewers to tap the related video link below for the full teaching: {parent_youtube_url}

Parent Title: {parent_title}
Category: {parent_category}
Scripture: {parent_scripture}
Summary: {parent_summary}
Detailed Notes: {parent_details}

Return only valid JSON:
{{
  "shorts": [
    {{
      "angle": "Tension Hook",
      "short_title": "Curiosity-sparking Short 1 title (under 62 chars)",
      "short_scripture": "Primary anchor verse reference",
      "short_summary": "1-2 sentence core insight for Short 1",
      "short_details": "<h3>Micro-Seed Focus: Tension Hook</h3><p>Concise teaching notes for Short 1, ending with a reference to the full devotional: {parent_youtube_url}</p>",
      "creative_brief": "45-second Micro-Seed Short (Tension Hook): open with the relatable struggle, deliver one sharp biblical contrast, and invite viewers to tap the related video link below for the full study ({parent_youtube_url})"
    }},
    {{
      "angle": "Word Study & Breakthrough",
      "short_title": "Curiosity-sparking Short 2 title (under 62 chars)",
      "short_scripture": "Primary anchor verse reference",
      "short_summary": "1-2 sentence core insight for Short 2",
      "short_details": "<h3>Micro-Seed Focus: Word Study</h3><p>Concise teaching notes and key Greek/Hebrew insight for Short 2, ending with a reference to the full devotional: {parent_youtube_url}</p>",
      "creative_brief": "45-second Micro-Seed Short (Word Study & Breakthrough): unpack the key Greek/Hebrew insight or paradox and invite viewers to tap the related video link below for the full study ({parent_youtube_url})"
    }}
  ]
}}
"""
    extracted_shorts = []
    try:
        micro_resp = generate_with_fallback(micro_prompt, max_attempts=4)
        micro_data = parse_json_response(micro_resp.text)
        if isinstance(micro_data, dict) and isinstance(micro_data.get("shorts"), list):
            extracted_shorts = [item for item in micro_data["shorts"] if isinstance(item, dict) and item.get("short_details")]
    except Exception as exc:
        print(f"WARNING: Gemini 2-Angle Micro-Seed extraction failed ({exc}); using deterministic fallback.")

    if len(extracted_shorts) < 2:
        fallback_pair = build_fallback_micro_seeds(
            parent_title, parent_scripture, parent_summary, parent_details, parent_youtube_url
        )
        for fb in fallback_pair:
            if len(extracted_shorts) >= 2:
                break
            extracted_shorts.append(fb)

    # Map dynamically to the exact headers in Sheet1 (with standard A-P fallbacks)
    id_col = find_column("ID") or 1
    title_col = find_column("Title") or 2
    cat_col = find_column("Category") or 3
    scrip_col = find_column("Scripture") or 4
    sum_col = find_column("Summary") or 5
    det_col = find_column("Details") or 6
    brief_col = find_column("Creative Brief") or 11
    theme_col = find_column("Visual Theme") or 13
    voice_col = find_column("Voice Style") or 14

    day_offsets = [1, 3]
    created_children = []
    summary_tags = []

    for idx, item in enumerate(extracted_shorts[:2]):
        angle_label = str(item.get("angle") or f"Angle {idx + 1}").strip()
        short_title = str(item.get("short_title") or f"{parent_title} — {angle_label}").strip()
        if "(short)" not in short_title.casefold():
            short_title = f"{short_title} (Short)"
        short_scripture = str(item.get("short_scripture") or parent_scripture).strip() or parent_scripture
        short_summary = str(item.get("short_summary") or parent_summary).strip() or parent_summary
        short_details = str(item.get("short_details") or "").strip()
        if parent_youtube_url and parent_youtube_url not in short_details:
            short_details += f"\n<p>Watch the full devotional teaching: {html.escape(parent_youtube_url)}</p>"
        short_brief = str(item.get("creative_brief") or "").strip()

        afternoon_iso = find_next_afternoon_sast_slot(
            parent_scheduled_iso,
            records,
            min_days_ahead=day_offsets[idx],
        )

        row_width = max(len(headers), SPINOFF_STATUS_COL)
        new_row = [""] * row_width
        new_row[id_col - 1] = str(uuid.uuid4())
        new_row[title_col - 1] = short_title
        new_row[cat_col - 1] = parent_category
        new_row[scrip_col - 1] = short_scripture
        new_row[sum_col - 1] = short_summary
        new_row[det_col - 1] = short_details
        new_row[STATUS_COL - 1] = "Ready"
        new_row[SCHEDULE_COL - 1] = afternoon_iso
        new_row[FORMAT_COL - 1] = "Short"
        new_row[brief_col - 1] = short_brief
        new_row[theme_col - 1] = parent_theme
        new_row[voice_col - 1] = parent_voice
        new_row[MIX_LEVEL_COL - 1] = parent_mix
        parent_tag = parent_id[:8] if parent_id else f"row-{parent_row_number}"
        new_row[SPINOFF_STATUS_COL - 1] = f"Micro-Seed ({angle_label}) from Row {parent_row_number} ({parent_tag})"

        new_row_number = len(records) + 2
        sheets_call_with_retry(sheet.append_row, new_row, value_input_option="USER_ENTERED")

        new_row_dict = {
            headers[i]: (new_row[i] if i < len(new_row) else "")
            for i in range(len(headers))
        }
        records.append(new_row_dict)
        created_children.append((new_row_number, new_row_dict))
        summary_tags.append(f"Row {new_row_number} @ {afternoon_iso}")
        print(
            f"Enhancement #2 complete: Queued Short {idx + 1}/2 ('{short_title}') "
            f"on Row {new_row_number} for {afternoon_iso}."
        )

    spinoff_note = f"Created 2 Shorts ({', '.join(summary_tags)})"
    sheets_call_with_retry(sheet.update_cell, parent_row_number, SPINOFF_STATUS_COL, spinoff_note)
    parent_row["Spinoff Status"] = spinoff_note
    return created_children


def get_next_rotated_drive_asset(folder_name, state_key, asset_kind="image"):
    """
    Find all matching media files currently in `folder_name` (All_BG / All_MUSIC),
    read `state_key` (LAST_BG_INDEX / LAST_MUSIC_INDEX) from `_PipelineState`,
    increment by 1, wrap back to 1 if > total count, persist the updated index,
    and return `(file_id, file_name)`.
    """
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
        q_files = (
            f"'{folder_id}' in parents and "
            f"{mime_filter} and trashed = false"
        )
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
    """
    Download a Drive asset:
    - If `file_ref` is 'none', return ('', '').
    - If `fallback_folder_name` + `state_key` are provided and `file_ref` is blank, 'auto',
      or a text description, rotate dynamically using `LAST_BG_INDEX` / `LAST_MUSIC_INDEX`.
    - Otherwise, if `file_ref` is a specific Drive URL, File ID, or exact filename, download that file.
    """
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
            result = drive_service.files().list(
                q=f"name = '{escaped_name}' and trashed = false",
                fields="files(id,name)",
                pageSize=1,
            ).execute()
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


# --- 2b. NOTIFICATION-ONLY DISPATCH FOR ROWS IN PENDING REVIEW ---
if DISPATCH_ACTION == "send_approval_notifications":
    sent_count = 0
    for row_number, row in enumerate(records, start=2):
        status = str(value_from_row(row, "Video Status")).strip().casefold()
        if status not in ("pending review", "review"):
            continue

        study_title = str(value_from_row(row, "Title", default="Untitled Study")).strip()
        youtube_url = str(value_from_row(row, "YouTube URL")).strip()
        scheduled_sast = str(value_from_row(row, "Scheduled Date")).strip()
        existing_social_post = str(value_from_row(row, "Social Post")).strip()
        existing_comment_status = str(value_from_row(row, "Comment Status")).strip()
        existing_playlist_status = str(value_from_row(row, "Playlist Status")).strip()
        existing_alt_title = str(value_from_row(row, "Alt Title")).strip()
        existing_alt_hook = str(value_from_row(row, "Alt Thumbnail Hook")).strip()
        row_is_short = str(value_from_row(row, "Video Format")).strip().casefold() == "short"
        row_parent_url = (
            extract_first_youtube_url(
                value_from_row(row, "Details"),
                value_from_row(row, "Creative Brief"),
            )
            if row_is_short
            else ""
        )
        row_parent_title = find_parent_study_title(row_parent_url) if row_parent_url else ""

        print(f"Sending approval notification for row {row_number}: {study_title}")
        send_review_notification(
            row_number,
            study_title,
            youtube_url,
            scheduled_sast=scheduled_sast,
            social_post=existing_social_post,
            comment_status=existing_comment_status,
            playlist_status=existing_playlist_status,
            is_short_video=row_is_short,
            parent_study_url=row_parent_url,
            parent_study_title=row_parent_title,
            alt_title=existing_alt_title,
            alt_thumbnail_hook=existing_alt_hook,
            raise_on_missing_secrets=True,
        )
        sent_count += 1

    if sent_count == 0:
        print("No rows marked Pending Review. Nothing to notify.")
    else:
        print(f"Successfully sent {sent_count} approval notification(s).")
    sys.exit(0)

# --- 3. STAGE 2: PUBLISH AN APPROVED VIDEO IMMEDIATELY BEFORE RENDERING A NEW ONE ---
for row_number, row in enumerate(records, start=2):
    status = str(value_from_row(row, "Video Status")).strip().casefold()
    if status != "approved":
        continue

    row_title = str(value_from_row(row, "Title", default="Untitled Study")).strip()
    row_category = str(value_from_row(row, "Category")).strip()
    row_scripture = str(value_from_row(row, "Scripture")).strip()
    row_is_short = str(value_from_row(row, "Video Format")).strip().casefold() == "short"
    video_url = str(value_from_row(row, "YouTube URL")).strip()
    video_id = youtube_video_id(video_url)
    if not video_id:
        print(f"Row {row_number} ('{row_title}') is Approved but has no valid YouTube URL; skipping.")
        continue

    live_info = get_youtube_video_details(video_id)
    if live_info is None:
        print(f"WARNING: Row {row_number} ('{row_title}') references video {video_id}, which was not found on YouTube.")
        sheets_call_with_retry(
            sheet.update_cell,
            row_number,
            STATUS_COL,
            "Missing on YouTube",
        )
        continue

    print(
        f"Matched Row {row_number} ('{row_title}') -> YouTube Video {video_id} "
        f"('{live_info['yt_title']}'), current privacyStatus='{live_info['privacy_status']}'."
    )

    existing_sched = str(value_from_row(row, "Scheduled Date")).strip()
    existing_social_post = str(value_from_row(row, "Social Post")).strip()
    existing_comment_status = str(value_from_row(row, "Comment Status")).strip()
    existing_playlist_status = str(value_from_row(row, "Playlist Status")).strip()
    canonical_yt_url = video_url or f"https://www.youtube.com/watch?v={video_id}"

    # Case A: Video is already Public on YouTube
    if live_info["privacy_status"] == "public":
        published_sast = format_iso_to_sast(
            live_info["published_at"],
            fallback_iso=existing_sched or datetime.now(SAST_TZ).isoformat(timespec="seconds"),
        )
        print(
            f"Row {row_number} ('{row_title}', video {video_id}) is already Public on YouTube "
            f"(publishedAt={published_sast}). Syncing sheet to 'Published'."
        )
    else:
        # Case B: Video is Unlisted or Private -> Make Public immediately
        print(f"Publishing approved row {row_number} ('{row_title}'), video {video_id}, immediately as Public.")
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
        published_sast = datetime.now(SAST_TZ).isoformat(timespec="seconds")

    batch_updates = [
        {"range": gspread.utils.rowcol_to_a1(row_number, SCHEDULE_COL), "values": [[published_sast]]},
        {"range": gspread.utils.rowcol_to_a1(row_number, STATUS_COL), "values": [["Published"]]},
    ]

    if existing_social_post and not existing_comment_status.casefold().startswith("posted"):
        s2_parent_url = (
            extract_first_youtube_url(
                value_from_row(row, "Details"),
                value_from_row(row, "Creative Brief"),
            )
            if row_is_short
            else ""
        )
        s2_rel_title, s2_rel_url = (
            ("", "")
            if row_is_short
            else find_related_devotional_for_continue_study(
                current_row_number=row_number,
                category_name=row_category,
                exclude_video_id=video_id,
            )
        )
        s2_continue_line = (
            f"📖 Continue the Study ({row_category}): {s2_rel_title}\n{s2_rel_url}"
            if (s2_rel_url and row_category)
            else (f"📖 Continue the Study: {s2_rel_title}\n{s2_rel_url}" if s2_rel_url else "")
        )
        s2_comment = format_question_first_comment(
            existing_social_post,
            fallback_study_title=row_title,
            continue_study_block=s2_continue_line,
        )
        s2_reply_seed = build_reply_seed_text(
            study_title=row_title,
            study_scripture=row_scripture,
            is_short=row_is_short,
            parent_study_url=s2_parent_url,
            related_dev_title=s2_rel_title,
            related_dev_url=s2_rel_url,
        )
        comment_result = post_youtube_comment(video_id, s2_comment, reply_seed_text=s2_reply_seed)
        batch_updates.append(
            {"range": gspread.utils.rowcol_to_a1(row_number, COMMENT_STATUS_COL), "values": [[comment_result]]}
        )

    if row_category:
        # Keep in-memory status synced so the playlist episode catalog reflects this Published study
        row["Video Status"] = "Published"
        if not existing_playlist_status.casefold().startswith("added:"):
            playlist_result = assign_video_to_category_playlist(video_id, row_category)
            batch_updates.append(
                {"range": gspread.utils.rowcol_to_a1(row_number, PLAYLIST_STATUS_COL), "values": [[playlist_result]]}
            )
        else:
            pl_id, pl_title, _ = resolve_playlist_for_category(row_category, auto_create=False)
            if pl_id:
                ensure_playlist_details(pl_id, pl_title, row_category)

    sheets_call_with_retry(sheet.batch_update, batch_updates)
    print(f"Row {row_number} ('{row_title}') is now Public on YouTube and marked 'Published' ({published_sast}).")

    # Safety-net fallback: if an older Devotional did not already generate its Shorts during Stage 1,
    # create the Micro-Seed Shorts now (duplicate guard skips if Stage 1 already created them).
    try:
        create_shorts_spinoff_micro_seed(
            parent_row_number=row_number,
            parent_row=row,
            parent_youtube_url=canonical_yt_url,
            parent_scheduled_iso=published_sast,
        )
    except Exception as spinoff_err:
        print(f"WARNING: Row {row_number} published, but Micro-Seed Shorts spinoff failed: {spinoff_err}")

    sys.exit(0)


# --- 4. SHARED HELPERS FOR MULTI-SLIDE VIDEO, CAPTIONS, VOICE & AUDIO DUCKING ---
VOICE_FALLBACKS = {
    "en-PH-JamesNeural": "en-US-AndrewNeural",
    "en-ZA-LeahNeural": "en-US-JennyNeural",
    "en-US-AndrewNeural": "en-PH-JamesNeural",
    "en-US-BrianNeural": "en-US-AndrewNeural",
    "en-US-SteffanNeural": "en-US-AndrewNeural",
    "en-CA-LiamNeural": "en-US-AndrewNeural",
    "en-US-JennyNeural": "en-ZA-LeahNeural",
    "en-US-EmmaNeural": "en-US-JennyNeural",
    "en-CA-ClaraNeural": "en-US-JennyNeural",
}

PALETTES = {
    "navy_gold": ((20, 30, 48), "#F4EAD4", "#FFFFFF"),
    "forest_cream": ((24, 42, 34), "#E9DFC8", "#F8F9FA"),
    "burgundy_warm": ((48, 22, 28), "#F5E6CC", "#FFFFFF"),
    "midnight_amber": ((15, 23, 42), "#FBBF24", "#F8FAFC"),
    "royal_purple": ((36, 20, 54), "#F3E8FF", "#FFFFFF"),
    "olive_parchment": ((42, 48, 32), "#FAF3E0", "#FFFFFF"),
    "slate_silver": ((30, 41, 59), "#E2E8F0", "#FFFFFF"),
    "crimson_gold": ((69, 10, 10), "#FDE68A", "#FFFFFF"),
    "teal_sand": ((17, 48, 52), "#FEF3C7", "#FFFFFF"),
    "charcoal_copper": ((28, 25, 23), "#FED7AA", "#FAFAF9"),
    "indigo_pearl": ((30, 27, 75), "#E0E7FF", "#FFFFFF"),
    "cedar_linen": ((54, 34, 24), "#F5EBE0", "#FFFFFF"),
    "ocean_mist": ((12, 45, 72), "#BAE6FD", "#FFFFFF"),
}


def build_fallback_social_post(title, scripture, details_html, summary_text):
    """Create a clean, reflective post from the Details column if social_post is absent."""
    plain_details = re.sub(r"<[^>]+>", " ", str(details_html or ""))
    plain_details = re.sub(r"\s+", " ", html.unescape(plain_details)).strip()
    core_text = plain_details or str(summary_text or "").strip()
    excerpt = textwrap.shorten(core_text, width=320, placeholder="...")
    verse_tag = f" ({scripture})" if scripture else ""
    return (
        f"{title}{verse_tag}\n\n"
        f"{excerpt}\n\n"
        f"How does this truth challenge the way you walk with God today?\n\n"
        f"#BibleStudy #Scripture #ChristianLiving #Faith"
    )


def normalize_storyboard_slides(
    raw_slides,
    full_narration,
    title,
    scripture,
    subtitle,
    summary,
    is_short_video=False,
):
    """
    Validate and normalize Gemini's multi-slide list, preserving Gemini's
    tension-led Slide 1 heading when provided and falling back gracefully to
    paragraph-based slides so multi-slide rendering never crashes on malformed JSON.
    """
    paragraphs = [
        re.sub(r"\s+", " ", p).strip()
        for p in re.split(r"\n\s*\n", str(full_narration or ""))
        if p.strip()
    ]
    if not paragraphs:
        paragraphs = [str(full_narration or "").strip()]

    cleaned = []
    if isinstance(raw_slides, list):
        for idx, item in enumerate(raw_slides[:6]):
            if not isinstance(item, dict):
                continue
            s_kicker = re.sub(r"[*_#`~<>]", "", str(item.get("kicker", "")).strip()).upper()
            s_heading = re.sub(r"[*_#`~<>]", "", str(item.get("heading", "")).strip())
            s_body = re.sub(r"[*_#`~<>]", "", str(item.get("body", "")).strip())
            s_narr = re.sub(r"[*_#`~<>]", "", str(item.get("narration", "")).strip())
            if not s_heading and not s_body:
                continue
            cleaned.append({
                "kicker": s_kicker or ("TODAY'S FOCUS" if idx == 0 else f"PART {idx + 1}"),
                "heading": s_heading or title,
                "body": s_body or subtitle or scripture or summary[:140],
                "narration": s_narr,
            })

    if len(cleaned) >= 2:
        if not cleaned[0]["heading"]:
            cleaned[0]["heading"] = title
        return cleaned

    default_kickers = (
        ["TODAY'S FOCUS", "KEY TRUTH & PRAYER"]
        if is_short_video
        else ["TODAY'S FOCUS", "SCRIPTURE ANCHOR", "CORE TEACHING", "DAILY APPLICATION", "CLOSING PRAYER"]
    )
    target_count = min(len(default_kickers), max(2, len(paragraphs)))
    fallback_slides = []
    for i in range(target_count):
        p_text = paragraphs[i] if i < len(paragraphs) else paragraphs[-1]
        excerpt = textwrap.shorten(p_text, width=135, placeholder="...")
        if i == 0:
            h_text = title
            b_text = subtitle or scripture or excerpt
        elif i == 1 and scripture:
            h_text = scripture
            b_text = excerpt
        else:
            h_text = default_kickers[i].title()
            b_text = excerpt
        fallback_slides.append({
            "kicker": default_kickers[i],
            "heading": h_text,
            "body": b_text,
            "narration": p_text,
        })
    return fallback_slides


def clean_narration(raw_text):
    """Clean markdown while preserving paragraph boundaries as natural spoken pauses between points."""
    value = re.sub(r"[*_#`~<>]", "", str(raw_text or ""))
    raw_blocks = re.split(r"\n\s*\n", value)
    if len(raw_blocks) == 1:
        raw_blocks = value.splitlines()

    paragraphs = []
    for block in raw_blocks:
        cleaned_block = re.sub(r"\s+", " ", block).strip()
        if cleaned_block:
            if cleaned_block[-1] not in ".!?":
                cleaned_block += "."
            paragraphs.append(cleaned_block)

    # Trailing ellipsis + paragraph break produces a natural ~0.9s contemplative pause in Edge TTS
    return " ...\n\n".join(paragraphs)


def normalize_edge_tts_rate(raw_rate, default="-6%"):
    """
    Normalize a speech-rate string (e.g., '0%', '-8%', '+4%') so it always conforms
    to Edge TTS's signed percentage requirement ('+0%', '-8%', '+4%').
    """
    val = str(raw_rate or "").strip()
    match = re.fullmatch(r"([+-]?)(\d+)%", val)
    if not match:
        return default
    sign, digits = match.group(1), match.group(2)
    num = int(digits)
    if num == 0:
        return "+0%"
    clamped = min(num, 50)
    return f"{sign or '+'}{clamped}%"


async def synthesize_voiceover(text, output_path, voice_name="en-PH-JamesNeural", speech_rate="-6%"):
    """
    Synthesize MP3 narration with Edge TTS and capture WordBoundary timing events
    (in seconds) so burned-in phrase captions, slide transitions, and audio ducking stay synchronized.
    """
    cleaned = clean_narration(text)
    if not cleaned:
        raise RuntimeError("Narration was empty after text cleanup.")
    fallback_voice = VOICE_FALLBACKS.get(voice_name, "en-US-AndrewNeural")
    safe_rate = normalize_edge_tts_rate(speech_rate, default="-6%")

    for attempt in range(1, 5):
        voice = voice_name if attempt <= 2 else fallback_voice
        try:
            if os.path.exists(output_path):
                os.remove(output_path)
            print(f"Synthesizing voiceover ({voice}, rate='{safe_rate}'), attempt {attempt}/4...")
            communicator = edge_tts.Communicate(
                cleaned,
                voice,
                rate=safe_rate,
            )
            word_events = []
            with open(output_path, "wb") as audio_file:
                async for chunk in communicator.stream():
                    chunk_type = chunk.get("type")
                    if chunk_type == "audio":
                        audio_file.write(chunk["data"])
                    elif chunk_type == "WordBoundary":
                        word_text = str(chunk.get("text", "")).strip()
                        if word_text:
                            start_sec = float(chunk.get("offset", 0)) / 10_000_000.0
                            dur_sec = max(float(chunk.get("duration", 0)) / 10_000_000.0, 0.08)
                            word_events.append((start_sec, start_sec + dur_sec, word_text))

            if os.path.isfile(output_path) and os.path.getsize(output_path) > 1000:
                print(f"Captured {len(word_events)} word-boundary events for captions, slides & ducking.")
                return word_events, cleaned
            raise RuntimeError("TTS returned an empty or unusually small audio file.")
        except Exception as exc:
            print(f"TTS attempt {attempt}/4 failed: {exc}")
            if attempt < 4:
                await asyncio.sleep(attempt * 3)
    raise RuntimeError("Edge TTS failed after four attempts.")


def load_font(size, bold=False):
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
        ] if bold else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
        ]
    )
    for candidate in candidates:
        if os.path.isfile(candidate):
            return ImageFont.truetype(candidate, size=size)
    return ImageFont.load_default()


def wrap_to_width(draw, text, font, max_width):
    words = str(text or "").split()
    lines, current = [], ""
    for word in words:
        trial = f"{current} {word}".strip()
        if current and draw.textlength(trial, font=font) > max_width:
            lines.append(current)
            current = word
        else:
            current = trial
    if current:
        lines.append(current)
    return lines or [""]


def render_slide_layers(
    slide_info,
    slide_index,
    total_slides,
    target_w,
    target_h,
    study_title,
    study_scripture,
    card_subtitle,
    theme_colors,
    is_short_video=False,
    background_path="",
    zoom_margin_ratio=1.18,
):
    """
    Prepare two pre-rendered layers per slide:
    1. bg_canvas: supersampled background PIL Image (122% on Slide 1 hook, 118% on subsequent slides)
       with per-slide atmospheric tinting for clearly visible sub-pixel Ken Burns zoom & pan.
    2. fg_rgba: crisp static transparent RGBA overlay for the gold border, text, and slide counter.
    """
    bg_rgb, heading_color, body_color = theme_colors
    hi_w = int(round(target_w * zoom_margin_ratio))
    hi_h = int(round(target_h * zoom_margin_ratio))
    base_color = tuple(int(channel) for channel in bg_rgb)

    tint_overlays = [
        (10, 16, 30, 118),   # Slide 1 (Hook): cool sanctuary slate
        (24, 18, 10, 112),   # Slide 2 (Scripture): warm golden-amber tint
        (12, 22, 28, 118),   # Slide 3 (Teaching): deep teal-navy tint
        (20, 14, 24, 115),   # Slide 4 (Application): rich twilight tint
        (8, 12, 22, 128),    # Slide 5 (Closing Prayer): deep contemplative shadow
    ]
    overlay_rgba = tint_overlays[slide_index % len(tint_overlays)]

    if background_path and os.path.isfile(background_path):
        try:
            with Image.open(background_path) as source:
                bg_canvas = ImageOps.fit(source.convert("RGB"), (hi_w, hi_h), method=Image.Resampling.LANCZOS)
            overlay = Image.new("RGBA", (hi_w, hi_h), overlay_rgba)
            bg_canvas = Image.alpha_composite(bg_canvas.convert("RGBA"), overlay).convert("RGB")
        except Exception as exc:
            print(f"WARNING: Background image could not be used on slide {slide_index + 1}: {exc}")
            bg_canvas = Image.new("RGB", (hi_w, hi_h), base_color)
    else:
        bg_canvas = Image.new("RGB", (hi_w, hi_h), base_color)

    fg_canvas = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(fg_canvas)

    margin_x = int(target_w * 0.10)
    max_text_width = target_w - 2 * margin_x
    accent = heading_color

    frame_inset_x = int(target_w * 0.045)
    frame_inset_y = int(target_h * 0.045)
    draw.rounded_rectangle(
        (frame_inset_x, frame_inset_y, target_w - frame_inset_x, target_h - frame_inset_y),
        radius=max(18, int(target_w * 0.018)),
        outline=accent,
        width=max(2, int(target_w * 0.0025)),
    )

    kicker_font = load_font(int(target_w * (0.024 if is_short_video else 0.018)), bold=True)
    title_font = load_font(int(target_w * (0.046 if is_short_video else 0.048)), bold=True)
    subtitle_font = load_font(int(target_w * (0.034 if is_short_video else 0.031)))
    scripture_font = load_font(int(target_w * 0.022))
    footer_font = load_font(int(target_w * 0.018))

    kicker_text = str(slide_info.get("kicker") or "BIBLE STUDY").upper().strip()
    heading_text = str(slide_info.get("heading") or study_title).strip()
    body_text = str(slide_info.get("body") or card_subtitle).strip()
    scripture_text = study_scripture or "A Bible Study"

    title_lines = wrap_to_width(draw, heading_text, title_font, max_text_width)[:3]
    subtitle_lines = wrap_to_width(draw, body_text, subtitle_font, max_text_width)[:4]

    title_line_height = int(title_font.size * 1.25)
    subtitle_line_height = int(subtitle_font.size * 1.45)
    title_block_height = title_line_height * len(title_lines)
    subtitle_block_height = subtitle_line_height * len(subtitle_lines)
    combined_height = title_block_height + int(target_h * 0.042) + subtitle_block_height

    y = int((target_h - combined_height) / 2) - int(target_h * 0.055)

    bar_height = max(6, int(target_h * 0.007))
    bar_gap = int(target_h * 0.034)
    bar_y = y - bar_gap - bar_height
    draw.rounded_rectangle(
        (margin_x, bar_y, margin_x + int(target_w * 0.10), bar_y + bar_height),
        radius=4,
        fill=accent,
    )
    draw.text(
        (margin_x + int(target_w * 0.12), bar_y - int(kicker_font.size * 0.32)),
        kicker_text,
        font=kicker_font,
        fill=accent,
    )

    for line in title_lines:
        draw.text((margin_x, y), line, font=title_font, fill=heading_color)
        y += title_line_height

    y += int(target_h * 0.042)
    for line in subtitle_lines:
        draw.text((margin_x, y), line, font=subtitle_font, fill=body_color)
        y += subtitle_line_height

    scripture_y = int(target_h * 0.81)
    for line in wrap_to_width(draw, scripture_text, scripture_font, max_text_width)[:2]:
        draw.text((margin_x, scripture_y), line, font=scripture_font, fill=heading_color)
        scripture_y += int(scripture_font.size * 1.4)

    footer_y = int(target_h * 0.90)
    footer_left = f"{study_title[:44].upper()}  •  BIBLE STUDY"
    draw.text((margin_x, footer_y), footer_left, font=footer_font, fill=body_color)

    if total_slides > 1:
        counter_label = f"{slide_index + 1} / {total_slides}"
        counter_w = draw.textlength(counter_label, font=footer_font)
        draw.text((target_w - margin_x - counter_w, footer_y), counter_label, font=footer_font, fill=accent)

    return bg_canvas, np.array(fg_canvas, dtype=np.uint8)


def compute_slide_durations(
    slides,
    word_events,
    total_video_duration,
    crossfade_sec=0.75,
    fast_cut_hook=False,
):
    """
    Align slide durations to spoken narration paragraphs via WordBoundary timings
    (or proportional word counts), adding crossfade overlap so total concatenated
    video duration matches total_video_duration.
    When fast_cut_hook=True (long-form Devotionals with 3+ slides), caps Slide 1
    to a punchy 8.0-11.0s hook window (snapping to the nearest sentence pause)
    and redistributes the remaining runtime proportionally across Slides 2..N.
    """
    n = len(slides)
    if n <= 1:
        return [total_video_duration]

    word_counts = [max(len(str(s.get("narration") or "").split()), 1) for s in slides]
    total_words = sum(word_counts)

    boundaries = [0.0]
    if word_events and len(word_events) >= n * 2:
        cum_words = 0
        for idx in range(n - 1):
            cum_words += word_counts[idx]
            target_event_idx = min(
                max(1, int(round((cum_words / total_words) * len(word_events)))),
                len(word_events) - 1,
            )
            best_t = word_events[target_event_idx][0]
            search_lo = max(1, target_event_idx - 6)
            search_hi = min(len(word_events) - 1, target_event_idx + 6)
            best_gap = 0.35
            for j in range(search_lo, search_hi + 1):
                gap = word_events[j][0] - word_events[j - 1][1]
                if gap > best_gap:
                    best_gap = gap
                    best_t = word_events[j - 1][1] + (gap * 0.5)
            boundaries.append(max(boundaries[-1] + 2.5, min(best_t, total_video_duration - 2.5 * (n - idx - 1))))
    else:
        cursor = 0.0
        for idx in range(n - 1):
            seg = total_video_duration * (word_counts[idx] / total_words)
            cursor += seg
            boundaries.append(max(boundaries[-1] + 2.5, min(cursor, total_video_duration - 2.5 * (n - idx - 1))))

    boundaries.append(total_video_duration)
    raw_durations = [max(boundaries[i + 1] - boundaries[i], 2.5) for i in range(n)]

    # Upgrade #1: Fast-Cut Slide 1 Hook Pacing (8.0s - 11.0s on Devotionals with 3+ slides)
    if fast_cut_hook and n >= 3 and total_video_duration > 24.0:
        hook_target = min(max(raw_durations[0], 8.0), 11.0)
        if word_events:
            best_hook_t = hook_target
            best_pause = 0.22
            for j in range(1, len(word_events)):
                gap = word_events[j][0] - word_events[j - 1][1]
                mid_t = word_events[j - 1][1] + (gap * 0.5)
                if 7.8 <= mid_t <= 11.2 and gap > best_pause:
                    best_pause = gap
                    best_hook_t = mid_t
            hook_target = best_hook_t

        remaining_raw = sum(raw_durations[1:])
        remaining_target = max(total_video_duration - hook_target, 2.5 * (n - 1))
        if remaining_raw > 0:
            raw_durations[0] = hook_target
            for i in range(1, n):
                raw_durations[i] = max(2.5, raw_durations[i] * (remaining_target / remaining_raw))

    target_sum = total_video_duration + crossfade_sec * (n - 1)
    scale = target_sum / sum(raw_durations)
    durations = [d * scale for d in raw_durations]
    durations[-1] += target_sum - sum(durations)
    return durations


def make_ken_burns_slide_clip(bg_pil_img, fg_rgba_arr, out_w, out_h, slide_duration, slide_index=0):
    """
    Apply a clearly visible sub-pixel Ken Burns zoom + gentle directional pan (BILINEAR)
    to the background while keeping foreground text and borders completely locked.
    """
    hi_w, hi_h = bg_pil_img.size
    max_dx = max(0.0, float(hi_w - out_w))
    max_dy = max(0.0, float(hi_h - out_h))

    pan_patterns = [
        (0.20, 0.30),  # Drift toward top-left
        (0.80, 0.35),  # Drift toward top-right
        (0.30, 0.70),  # Drift toward bottom-left
        (0.75, 0.65),  # Drift toward bottom-right
        (0.50, 0.25),  # Drift upward toward center
    ]
    anchor_x, anchor_y = pan_patterns[slide_index % len(pan_patterns)]

    fg_rgb = fg_rgba_arr[:, :, :3].astype(np.float32)
    fg_alpha = (fg_rgba_arr[:, :, 3:4].astype(np.float32)) / 255.0
    inv_alpha = 1.0 - fg_alpha

    def make_frame(t):
        progress = float(np.clip(t / max(slide_duration, 0.01), 0.0, 1.0))

        crop_w = hi_w - max_dx * progress
        crop_h = hi_h - max_dy * progress
        slack_x = hi_w - crop_w
        slack_y = hi_h - crop_h

        x0 = slack_x * anchor_x
        y0 = slack_y * anchor_y

        scale_x = crop_w / float(out_w)
        scale_y = crop_h / float(out_h)

        zoomed_bg = bg_pil_img.transform(
            (out_w, out_h),
            Image.Transform.AFFINE,
            (scale_x, 0.0, x0, 0.0, scale_y, y0),
            resample=Image.Resampling.BILINEAR,
        )
        bg_arr = np.asarray(zoomed_bg, dtype=np.float32)
        blended = bg_arr * inv_alpha + fg_rgb * fg_alpha
        return np.clip(blended, 0, 255).astype(np.uint8)

    return VideoClip(make_frame, duration=slide_duration)


def build_animated_slide_clips(
    slides,
    out_w,
    out_h,
    background_path,
    word_events,
    total_duration,
    study_title,
    study_scripture,
    card_subtitle,
    theme_colors,
    is_short_video=False,
):
    """Build timed smooth sub-pixel Ken Burns slides joined by gentle crossfades (with Fast-Cut 22% zoom on Slide 1 hook)."""
    n = len(slides)
    crossfade_sec = 0.75 if (n > 1 and total_duration > n * 2.5) else 0.0
    fast_cut = (not is_short_video and n >= 3)
    durations = compute_slide_durations(
        slides,
        word_events,
        total_duration,
        crossfade_sec=crossfade_sec,
        fast_cut_hook=fast_cut,
    )

    clips = []
    for idx, (slide_info, s_dur) in enumerate(zip(slides, durations)):
        slide_zoom_ratio = 1.22 if (idx == 0 and fast_cut) else 1.18
        bg_pil, fg_rgba = render_slide_layers(
            slide_info=slide_info,
            slide_index=idx,
            total_slides=n,
            target_w=out_w,
            target_h=out_h,
            study_title=study_title,
            study_scripture=study_scripture,
            card_subtitle=card_subtitle,
            theme_colors=theme_colors,
            is_short_video=is_short_video,
            background_path=background_path,
            zoom_margin_ratio=slide_zoom_ratio,
        )
        kb_clip = make_ken_burns_slide_clip(
            bg_pil_img=bg_pil,
            fg_rgba_arr=fg_rgba,
            out_w=out_w,
            out_h=out_h,
            slide_duration=s_dur,
            slide_index=idx,
        )
        if idx > 0 and crossfade_sec > 0:
            kb_clip = kb_clip.crossfadein(crossfade_sec)
        clips.append(kb_clip)

    if len(clips) == 1:
        combined = clips[0].set_duration(total_duration)
    else:
        combined = concatenate_videoclips(
            clips,
            method="compose",
            padding=-crossfade_sec,
        ).set_duration(total_duration)

    hook_mode_label = "fast-cut 22% Slide 1 hook" if fast_cut else "18% zoom+pan"
    print(
        f"Built {len(clips)} Ken Burns slide(s) ({hook_mode_label}) with {crossfade_sec:.2f}s crossfades "
        f"(durations: {[round(d, 1) for d in durations]}s)."
    )
    return combined, clips


def make_youtube_thumbnail(output_path, hook_text, scripture_text, background_path="", theme_name="navy_gold"):
    """
    Renders a high-contrast 1280x720 YouTube thumbnail (< 2MB JPEG) using Pillow,
    combining the downloaded Drive background, a dark radial vignette, a 3-4 word
    hook, and a scripture reference badge.
    """
    width, height = 1280, 720
    t_bg_rgb, t_heading_color, t_body_color = PALETTES.get(theme_name, PALETTES["navy_gold"])
    base_color = tuple(int(c) for c in t_bg_rgb)

    if background_path and os.path.isfile(background_path):
        try:
            with Image.open(background_path) as source:
                canvas = ImageOps.fit(source.convert("RGB"), (width, height), method=Image.Resampling.LANCZOS)
        except Exception as exc:
            print(f"WARNING: Thumbnail background failed ({exc}); using theme color.")
            canvas = Image.new("RGB", (width, height), base_color)
    else:
        canvas = Image.new("RGB", (width, height), base_color)

    y_grid, x_grid = np.ogrid[:height, :width]
    center_x, center_y = width / 2.0, height / 2.0
    dist = np.sqrt(((x_grid - center_x) / (width * 0.55)) ** 2 + ((y_grid - center_y) / (height * 0.55)) ** 2)
    alpha_mask = np.clip(115 + (dist ** 1.6) * 95, 115, 225).astype(np.uint8)

    vignette_rgba = np.zeros((height, width, 4), dtype=np.uint8)
    vignette_rgba[:, :, 3] = alpha_mask
    vignette_img = Image.fromarray(vignette_rgba, mode="RGBA")
    canvas = Image.alpha_composite(canvas.convert("RGBA"), vignette_img).convert("RGB")

    draw = ImageDraw.Draw(canvas)

    draw.rounded_rectangle(
        (24, 24, width - 24, height - 24),
        radius=20,
        outline=t_heading_color,
        width=4,
    )

    badge_text = (scripture_text or "BIBLE STUDY").upper().strip()
    if len(badge_text) > 34:
        badge_text = badge_text[:31].rsplit(" ", 1)[0] + "..."
    badge_font = load_font(30, bold=True)
    badge_bbox = draw.textbbox((0, 0), badge_text, font=badge_font)
    badge_w = (badge_bbox[2] - badge_bbox[0]) + 56
    badge_h = 54
    badge_x = (width - badge_w) // 2
    badge_y = 78

    draw.rounded_rectangle(
        (badge_x, badge_y, badge_x + badge_w, badge_y + badge_h),
        radius=27,
        fill=t_heading_color,
    )
    draw.text(
        (width // 2, badge_y + badge_h // 2),
        badge_text,
        font=badge_font,
        fill=base_color,
        anchor="mm",
    )

    hook_font = load_font(96, bold=True)
    max_hook_width = int(width * 0.84)
    hook_lines = wrap_to_width(draw, hook_text, hook_font, max_hook_width)[:3]

    if len(hook_lines) >= 3:
        hook_font = load_font(78, bold=True)
        hook_lines = wrap_to_width(draw, hook_text, hook_font, max_hook_width)[:3]

    line_height = int(hook_font.size * 1.18)
    total_text_h = line_height * len(hook_lines)
    start_y = ((height - total_text_h) // 2) + 28

    for line in hook_lines:
        line_y = start_y + (line_height // 2)
        draw.text((width // 2 + 5, line_y + 5), line, font=hook_font, fill=(0, 0, 0), anchor="mm")
        draw.text((width // 2, line_y), line, font=hook_font, fill=t_body_color, anchor="mm")
        start_y += line_height

    bar_w = 180
    draw.rounded_rectangle(
        ((width - bar_w) // 2, height - 86, (width + bar_w) // 2, height - 78),
        radius=4,
        fill=t_heading_color,
    )

    canvas.save(output_path, format="JPEG", quality=88, optimize=True)
    print(f"Generated 1280x720 YouTube thumbnail ('{hook_text}') -> {output_path}")


def build_phrase_cues(word_events, fallback_text, total_audio_duration, is_short_video=False):
    """
    Group WordBoundary events into readable 4-6 word phrase cues (start_sec, end_sec, text).
    Falls back to proportional word-count segmentation if word_events is empty.
    """
    cues = []
    if word_events:
        max_words = 5 if is_short_video else 6
        buf_words = []
        buf_start = None
        last_end = 0.0

        for start_s, end_s, word in word_events:
            clean_tok = word.strip()
            if not clean_tok or clean_tok == "...":
                continue

            if buf_words and (start_s - last_end) > 0.45:
                cues.append((buf_start, max(last_end + 0.08, buf_start + 0.25), " ".join(buf_words)))
                buf_words = []
                buf_start = None

            if buf_start is None:
                buf_start = start_s
            buf_words.append(clean_tok)
            last_end = end_s

            if len(buf_words) >= max_words or clean_tok[-1] in ".!?;:":
                cues.append((buf_start, max(last_end + 0.06, buf_start + 0.25), " ".join(buf_words)))
                buf_words = []
                buf_start = None

        if buf_words and buf_start is not None:
            cues.append((buf_start, max(last_end + 0.12, buf_start + 0.30), " ".join(buf_words)))

    if not cues:
        clean_words = [w for w in fallback_text.replace("...", " ").split() if w]
        if not clean_words:
            return []
        chunk_size = 5 if is_short_video else 6
        chunks = [" ".join(clean_words[i:i + chunk_size]) for i in range(0, len(clean_words), chunk_size)]
        total_w = sum(len(c.split()) for c in chunks)
        cursor = 0.15
        usable_dur = max(total_audio_duration - 0.3, 1.0)
        for chunk in chunks:
            seg_dur = usable_dur * (len(chunk.split()) / max(total_w, 1))
            cues.append((cursor, cursor + seg_dur, chunk))
            cursor += seg_dur

    normalized = []
    for idx, (s_time, e_time, phrase) in enumerate(cues):
        s_clamped = max(0.0, s_time)
        e_clamped = min(total_audio_duration, e_time)
        if idx + 1 < len(cues):
            next_s = max(0.0, cues[idx + 1][0])
            if e_clamped > next_s:
                e_clamped = next_s
        if e_clamped - s_clamped >= 0.15:
            normalized.append((s_clamped, e_clamped, phrase))
    return normalized


def build_caption_clips(cues, video_w, video_h, theme_colors, is_short_video=False):
    """Pre-render crisp Pillow RGBA lower-third caption pills and wrap them as timed ImageClips."""
    if not cues:
        return []

    _, heading_color, body_color = theme_colors
    font_size = int(video_w * (0.044 if is_short_video else 0.030))
    cap_font = load_font(font_size, bold=True)
    max_box_w = int(video_w * (0.86 if is_short_video else 0.78))
    pad_x = int(font_size * 0.85)
    pad_y = int(font_size * 0.45)
    line_gap = int(font_size * 0.25)

    center_y = int(video_h * (0.69 if is_short_video else 0.67))
    dummy_draw = ImageDraw.Draw(Image.new("RGBA", (10, 10)))

    caption_clips = []
    for start_s, end_s, phrase in cues:
        lines = wrap_to_width(dummy_draw, phrase, cap_font, max_box_w - 2 * pad_x)[:2]
        line_metrics = []
        max_line_w = 0
        total_h = 0
        for line in lines:
            bbox = dummy_draw.textbbox((0, 0), line, font=cap_font)
            lw = bbox[2] - bbox[0]
            lh = bbox[3] - bbox[1]
            line_metrics.append((line, lw, lh, bbox[0], bbox[1]))
            max_line_w = max(max_line_w, lw)
            total_h += lh

        if len(lines) > 1:
            total_h += line_gap * (len(lines) - 1)

        pill_w = max_line_w + 2 * pad_x
        pill_h = total_h + 2 * pad_y
        pill_img = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
        p_draw = ImageDraw.Draw(pill_img)

        p_draw.rounded_rectangle(
            (0, 0, pill_w - 1, pill_h - 1),
            radius=max(14, int(font_size * 0.45)),
            fill=(10, 15, 28, 215),
            outline=heading_color,
            width=2,
        )

        curr_y = pad_y
        for line, lw, lh, bx, by in line_metrics:
            text_x = (pill_w - lw) // 2 - bx
            text_y = curr_y - by
            p_draw.text((text_x + 2, text_y + 2), line, font=cap_font, fill=(0, 0, 0, 220))
            p_draw.text((text_x, text_y), line, font=cap_font, fill=body_color)
            curr_y += lh + line_gap

        pos_x = (video_w - pill_w) // 2
        pos_y = center_y - (pill_h // 2)

        clip = (
            ImageClip(np.array(pill_img))
            .set_start(start_s)
            .set_duration(end_s - start_s)
            .set_position((pos_x, pos_y))
        )
        caption_clips.append(clip)

    print(f"Prepared {len(caption_clips)} burned-in lower-third caption overlays.")
    return caption_clips


# --- MULTI-TRACK AUDIO NORMALIZATION & SPEECH-DRIVEN DUCKING ---
MIX_LEVEL_PRESETS = {
    "mute": 0.00,
    "off": 0.00,
    "none": 0.00,
    "subtle": 0.08,
    "low": 0.08,
    "balanced": 0.12,
    "default": 0.12,
    "medium": 0.12,
    "present": 0.18,
    "high": 0.18,
}


def resolve_mix_level(raw_value):
    """
    Parse Mix Level from Google Sheets ('Subtle', 'Balanced', 'Present', 'Mute',
    or numeric percentages like '10%' or '0.10') into a base amplitude multiplier.
    """
    val = str(raw_value or "").strip().casefold()
    if not val:
        return MIX_LEVEL_PRESETS["balanced"], "Balanced"
    if val in MIX_LEVEL_PRESETS:
        return MIX_LEVEL_PRESETS[val], val.capitalize()

    try:
        if val.endswith("%"):
            parsed = float(val[:-1].strip()) / 100.0
        else:
            parsed = float(val)
            if parsed > 1.0:
                parsed /= 100.0
        clamped = max(0.0, min(parsed, 0.50))
        return clamped, f"Custom ({clamped:.2f})"
    except ValueError:
        print(f"WARNING: Unrecognized Mix Level '{raw_value}'; defaulting to Balanced (0.12).")
        return MIX_LEVEL_PRESETS["balanced"], "Balanced"


def normalize_audio_clip_rms(clip, target_dbfs=-18.0):
    """
    Normalize a MoviePy AudioClip's active RMS loudness to target_dbfs (with peak safety)
    so quiet and loud Google Drive soundtracks enter the mix at a uniform baseline.
    """
    try:
        samples = clip.to_soundarray(fps=22050)
        if samples is None or len(samples) == 0:
            return clip

        mono = samples.mean(axis=1) if samples.ndim > 1 else samples
        abs_mono = np.abs(mono)
        peak = float(np.max(abs_mono))
        if peak < 1e-6:
            return clip

        active = mono[abs_mono > (peak * 0.05)]
        rms = float(np.sqrt(np.mean(np.square(active if len(active) > 0 else mono))))
        if rms < 1e-6:
            return clip

        target_linear_rms = 10.0 ** (target_dbfs / 20.0)
        gain = target_linear_rms / rms
        max_safe_gain = 0.891 / peak
        applied_gain = min(gain, max_safe_gain)
        current_dbfs = 20.0 * np.log10(rms)
        print(
            f"Normalized soundtrack loudness from {current_dbfs:.1f} dBFS "
            f"(gain={applied_gain:.2f}x)."
        )
        return clip.volumex(applied_gain)
    except Exception as exc:
        print(f"WARNING: RMS normalization skipped ({exc}); using raw soundtrack level.")
        return clip


def build_speech_intervals(word_events, voice_duration, merge_gap=0.42):
    """
    Merge consecutive spoken words separated by less than merge_gap (0.42s) into
    continuous speech intervals so background music stays steady across words within a
    sentence and swells cleanly during the ~0.9s contemplative paragraph pauses.
    """
    if not word_events:
        return [(0.15, max(voice_duration - 0.15, 0.25))]

    raw_spans = []
    for start_s, end_s, token in word_events:
        if str(token).strip() and str(token).strip() != "...":
            raw_spans.append((max(0.0, float(start_s)), max(float(end_s), float(start_s) + 0.08)))

    if not raw_spans:
        return [(0.15, max(voice_duration - 0.15, 0.25))]

    raw_spans.sort(key=lambda item: item[0])
    merged = [list(raw_spans[0])]
    for start_s, end_s in raw_spans[1:]:
        if start_s - merged[-1][1] <= merge_gap:
            merged[-1][1] = max(merged[-1][1], end_s)
        else:
            merged.append([start_s, end_s])

    return [(s, e) for s, e in merged]


def build_ducked_music_track(
    raw_music_clip,
    total_duration,
    base_gain,
    word_events,
    voice_duration,
    duck_ratio=0.45,
    ramp_sec=0.18,
):
    """
    Loop, RMS-normalize, and dynamically duck the background music track:
    - Ducks smoothly to (base_gain * duck_ratio) while the narrator speaks
    - Swells gently back to base_gain during paragraph pauses and the outro tail
    - Applies clean fade-in and fade-out at the boundaries
    """
    normalized = normalize_audio_clip_rms(raw_music_clip, target_dbfs=-18.0)
    looped = audio_loop(normalized, duration=total_duration)
    speech_spans = build_speech_intervals(word_events, voice_duration, merge_gap=0.42)
    ducked_gain = base_gain * duck_ratio

    print(
        f"Applying dynamic audio ducking across {len(speech_spans)} speech block(s): "
        f"pause_gain={base_gain:.3f}, speech_gain={ducked_gain:.3f}."
    )

    def apply_ducking_envelope(get_frame, t):
        frame = get_frame(t)
        if np.isscalar(t):
            times = np.array([float(t)], dtype=np.float64)
            scalar_mode = True
        else:
            times = np.asarray(t, dtype=np.float64)
            scalar_mode = False

        env = np.full(times.shape, base_gain, dtype=np.float64)
        for sp_start, sp_end in speech_spans:
            r_in_start = sp_start - ramp_sec
            r_out_end = sp_end + ramp_sec
            if times[-1] < r_in_start or times[0] > r_out_end:
                continue

            in_mask = (times >= r_in_start) & (times < sp_start)
            if np.any(in_mask):
                alpha = (times[in_mask] - r_in_start) / max(ramp_sec, 1e-4)
                local_gain = base_gain + alpha * (ducked_gain - base_gain)
                env[in_mask] = np.minimum(env[in_mask], local_gain)

            hold_mask = (times >= sp_start) & (times <= sp_end)
            if np.any(hold_mask):
                env[hold_mask] = np.minimum(env[hold_mask], ducked_gain)

            out_mask = (times > sp_end) & (times <= r_out_end)
            if np.any(out_mask):
                alpha = (times[out_mask] - sp_end) / max(ramp_sec, 1e-4)
                local_gain = ducked_gain + alpha * (base_gain - ducked_gain)
                env[out_mask] = np.minimum(env[out_mask], local_gain)

        if scalar_mode:
            return frame * float(env[0])
        if frame.ndim == 2:
            return frame * env[:, np.newaxis]
        return frame * env

    ducked_clip = looped.fl(apply_ducking_envelope, keep_duration=True)
    fade_in_dur = min(0.8, total_duration * 0.15)
    fade_out_dur = min(1.4, total_duration * 0.25)
    ducked_clip = audio_fadein(ducked_clip, fade_in_dur)
    ducked_clip = audio_fadeout(ducked_clip, fade_out_dur)
    return ducked_clip


# --- 5. STAGE 1 RENDERER: RENDER, UPLOAD UNLISTED & SEND REVIEW NOTIFICATION ---
def render_and_stage_row(target_row, study):
    """
    Render a single study row (Devotional or Short) with Presentation-Style Blueprinting,
    dynamic Edge-TTS speech rate, Fast-Cut Slide 1 Hook Pacing, generate A/B title &
    thumbnail variants, upload to YouTube as Unlisted, route to category playlist (and
    sync playlist SEO details), post Question-First comment + reply seed, update Sheet1
    to Pending Review, send the Gmail review alert, and return (youtube_url, is_short).
    """
    study_title = str(value_from_row(study, "Title", default="Untitled Study")).strip()
    study_category = str(value_from_row(study, "Category")).strip()
    study_scripture = str(value_from_row(study, "Scripture")).strip()
    study_summary = str(value_from_row(study, "Summary")).strip()
    study_details = str(value_from_row(study, "Details")).strip()
    study_scheduled_sast = str(value_from_row(study, "Scheduled Date")).strip()

    video_format = str(value_from_row(study, "Video Format", default="Devotional")).strip()
    is_short = video_format.casefold() == "short"
    creative_brief = str(value_from_row(study, "Creative Brief")).strip()
    slide_breakdown = str(value_from_row(study, "Slide Breakdown")).strip()
    visual_theme = str(value_from_row(study, "Visual Theme", default="navy_gold")).strip().lower()
    voice_choice = str(value_from_row(study, "Voice Style")).strip()
    music_ref = str(value_from_row(study, "Music Track")).strip()
    background_ref = str(value_from_row(study, "Background Image")).strip()
    mix_level_raw = str(value_from_row(study, "Mix Level", default="Balanced")).strip()

    # Extract optional [Speech Rate: -8%] tag embedded by Code.gs (or optional "Speech Rate" column)
    speech_rate_col = str(value_from_row(study, "Speech Rate")).strip()
    rate_match = re.search(r"\[Speech Rate:\s*([+-]?\d+%)\s*\]", creative_brief, flags=re.IGNORECASE)
    speech_rate = normalize_edge_tts_rate(
        speech_rate_col or (rate_match.group(1) if rate_match else "-6%"),
        default="-6%",
    )
    # Strip technical rate tag from the Creative Brief text sent to Gemini
    clean_creative_brief = re.sub(
        r"\s*\[Speech Rate:\s*[+-]?\d+%\s*\]", "", creative_brief, flags=re.IGNORECASE
    ).strip()

    print(
        f"Rendering row {target_row}: {study_title} ({video_format} | "
        f"Category: {study_category or 'General'} | Mix Level: {mix_level_raw or 'Balanced'} | "
        f"Speech Rate: {speech_rate})."
    )

    local_background, used_bg_file_id = download_drive_asset(
        background_ref,
        f"drive_background_r{target_row}",
        fallback_folder_name=BG_FOLDER_NAME,
        state_key="LAST_BG_INDEX",
        asset_kind="image",
    )
    local_music, used_music_file_id = download_drive_asset(
        music_ref,
        f"drive_music_r{target_row}",
        fallback_folder_name=MUSIC_FOLDER_NAME,
        state_key="LAST_MUSIC_INDEX",
        asset_kind="audio",
    )

    # Resolve parent study (for Shorts) or next same-category Devotional (for Spoken Outro Bridge)
    parent_study_url = extract_first_youtube_url(study_details, creative_brief) if is_short else ""
    parent_study_title = find_parent_study_title(parent_study_url) if parent_study_url else ""

    related_dev_title, related_dev_url = (
        ("", "")
        if is_short
        else find_related_devotional_for_continue_study(
            current_row_number=target_row,
            category_name=study_category,
        )
    )

    tag_library_entries = load_tag_library()
    approved_tag_names = [tag for tag, _ in tag_library_entries]
    approved_tags_csv = ", ".join(f'"{t}"' for t in approved_tag_names)
    sample_json_tags = json.dumps(approved_tag_names[:6])

    length_guidance = (
        "45 to 55 seconds, approximately 115-135 words across 2 slides."
        if is_short
        else "3 to 4 minutes, approximately 450-550 words across 4 to 5 slides."
    )

    if is_short:
        slide_count_guidance = (
            "2 distinct slides (1: Tension & Anchor Verse, 2: Breakthrough & Open-Loop Call to Full Study)"
        )
    elif slide_breakdown:
        slide_count_guidance = (
            f"4 to 5 distinct slides following the exact structure and custom slide labels in this Slide Breakdown: "
            f"{slide_breakdown}"
        )
    else:
        slide_count_guidance = (
            "4 to 5 distinct slides whose structure, flow, and custom uppercase kickers strictly match "
            "the Presentation Style in the Creative Brief below (do NOT default to generic labels like "
            "'TODAY'S FOCUS', 'CORE TRUTH', or 'DAILY WALK' when a distinct presentation style is specified)"
        )

    slide_breakdown_line = (
        f"Mandatory Slide Breakdown (use these exact slide roles/kickers): {slide_breakdown}\n"
        if slide_breakdown
        else ""
    )

    format_title_guidance = (
        "Write a punchy, curiosity-driven Shorts title under 60 characters focusing on one surprising biblical insight + Scripture (e.g., 'Why God Delays Answering | Psalm 62')."
        if is_short
        else (
            "Write a high-CTR YouTube title (55 to 72 characters) that speaks directly to a relatable human struggle, "
            "emotional weight, or spiritual question people actually search for, followed by ' | [Primary Scripture]'. "
            "NEVER use dry, academic, or textbook phrasing (avoid words like 'Framework', 'Methodology', 'Overview', 'Analysis', or 'The Process of'). "
            "Examples of strong titles: 'Why Overthinking Keeps You Stuck | 1 Cor 3:19', "
            "'When God Feels Silent in the Storm | Psalm 62', 'How to Break Spiritual Exhaustion | Matthew 11:28'."
        )
    )
    short_related_cta_line = (
        "* Because this Short links to a full devotional via the YouTube Shorts Related Video button, "
        "end the final slide's narration with a brief, natural open-loop invitation to tap the related video link below "
        "to watch the full study (never read a raw URL aloud or tell viewers to click a description link).\n"
        if (is_short and parent_study_url)
        else ""
    )
    devotional_outro_bridge_line = (
        f"* Spoken Outro Bridge: Right after the closing line/prayer at the end of the final slide's narration, "
        f"add a warm 1-sentence invitation inviting the listener to continue their study in the video linked in the description, "
        f"'{related_dev_title}' (never read a raw URL aloud).\n"
        if (not is_short and related_dev_title)
        else ""
    )

    prompt = f"""
You are a reverent, Christ-centred Bible teacher and YouTube strategist creating a {video_format} devotional.
Write a cohesive spoken script and high-CTR packaging based only on the Bible study supplied below.

MANDATORY PRESENTATION STYLE (Creative Brief — this dictates HOW you open, structure, pace, and close the video):
{clean_creative_brief or "Warm, reverent, clear teaching ending with a short prayer."}
{slide_breakdown_line}Target length: {length_guidance}

Approved TagLibrary Database (choose ONLY from this exact list):
[{approved_tags_csv}]

Requirements:
* Presentation Style Fidelity: Treat the Creative Brief above as a strict structural blueprint, not a vague tone hint. Match its exact opening device (e.g., dismantling a myth, unpacking a Hebrew/Greek word, placing the listener inside a biblical scene, asking piercing questions, or walking through numbered steps), sentence cadence, and closing style (prayer, reflection question, or faith declaration). Vary your phrasing and transitions so this episode feels distinctly different from a generic devotional template.
* youtube_title: {format_title_guidance}
* alt_youtube_title: A distinct A/B test variant title (55 to 72 characters, ending with ' | [Primary Scripture]') using a different psychological angle (e.g., if youtube_title is a 'Why/When' struggle question, make alt_youtube_title a bold counter-intuitive truth or breakthrough promise).
* thumbnail_hook: A bold, high-contrast 3 to 4 word UPPERCASE hook for the YouTube thumbnail with NO trailing punctuation. It must create emotional tension, contrast, or curiosity and MUST NOT repeat the exact words of youtube_title (e.g., 'SILENCE IS NOT ABSENCE', 'STOP FIGHTING ALONE', 'THE HIDDEN TRAP', 'PEACE IN CHAOS').
* alt_thumbnail_hook: A distinct 3 to 4 word UPPERCASE A/B test thumbnail hook with NO trailing punctuation offering a contrasting emotional angle from thumbnail_hook (e.g., 'BEYOND HUMAN STRENGTH', 'THE KINGDOM SHIFT', 'NOT BY WILLPOWER').
* youtube_description: Open the first 2 sentences with a compelling, searchable summary of the real-life struggle and biblical answer (using natural search phrases people type into YouTube), followed by the Scripture references and a short closing prayer.
* youtube_tags: A JSON array of 10 to 14 tags chosen EXCLUSIVELY from the Approved TagLibrary Database list above that best fit the themes of this study. Copy the exact tag strings verbatim—do NOT invent new tags or include verse numbers.
* card_subtitle: A concise 1-2 sentence takeaway or anchor verse, under 28 words.
* slides: A JSON array of {slide_count_guidance}. Each slide object must contain:
  * "kicker": short uppercase label (2 to 4 words) tailored specifically to the Creative Brief / Slide Breakdown (e.g. "THE COMMON TRAP", "THE ORIGINAL WORD", "THE SCENE", "STEP 1", "CARRY THIS QUESTION", "BE STILL"). Avoid reusing generic labels like "TODAY'S FOCUS" or "DAILY WALK" unless no style is provided.
  * "heading": clear, bold slide title (3 to 8 words). On Slide 1, write a compelling, style-matched hook heading that matches the emotional promise of youtube_title rather than a dry academic title.
  * "body": concise 1-2 sentence on-screen takeaway or anchor verse (under 26 words, plain text)
  * "narration": natural spoken prose for that slide (no stage directions, bullets, or Markdown). For Slide 1 on a full Devotional, write a tight, gripping 2-sentence hook (~22-28 words, roughly 8-11 seconds spoken) in the exact voice of the Creative Brief—no generic channel greetings.
{short_related_cta_line}{devotional_outro_bridge_line}* Also set top-level "narration" to the exact concatenation of each slide's "narration" separated by a blank line (\\n\\n).
* social_post: A thought-provoking, engaging post (110 to 160 words) grounded strictly in the Detailed notes below. Open with a compelling hook that challenges conventional thinking or highlights a deep biblical contrast, use short mobile-friendly paragraphs (1-2 sentences each), end with a reflective question to spark meaningful comments and discussion, and include 3-4 relevant hashtags at the bottom (no HTML tags, no URL placeholder needed).
* Preserve the study's theological meaning and Scripture references. Do not invent quotations
  or claim that a paraphrase is a direct Bible quotation.

Study title: {study_title}
Category: {study_category}
Scripture: {study_scripture}
Summary: {study_summary}
Detailed notes: {study_details}

Return only valid JSON:
{{
  "youtube_title": "Relatable Struggle or Curiosity Hook | Scripture",
  "alt_youtube_title": "Contrasting Breakthrough or Paradox Angle | Scripture",
  "youtube_description": "Search-friendly 2-sentence hook answering the viewer's struggle.\\n\\nScripture references and closing prayer.",
  "youtube_tags": {sample_json_tags},
  "card_subtitle": "Short anchor Scripture or takeaway",
  "thumbnail_hook": "3 TO 4 WORD HOOK",
  "alt_thumbnail_hook": "ALT 3 TO 4 WORDS",
  "social_post": "Thought-provoking post based on Detailed notes ending with a reflective question and hashtags",
  "slides": [
    {{
      "kicker": "STYLE-MATCHED KICKER 1",
      "heading": "Slide 1 Style-Matched Hook Heading",
      "body": "Concise 1-2 sentence takeaway or anchor verse.",
      "narration": "Tight 2-sentence immediate hook in the Creative Brief style."
    }},
    {{
      "kicker": "STYLE-MATCHED KICKER 2",
      "heading": "Slide 2 Heading",
      "body": "Anchor Scripture text or key truth.",
      "narration": "Paragraph 2 following the Creative Brief structure."
    }}
  ],
  "narration": "Tight 2-sentence immediate hook in the Creative Brief style.\\n\\nParagraph 2 following the Creative Brief structure."
}}
"""

    script_response = generate_with_fallback(prompt)
    script_data = parse_json_response(script_response.text)

    raw_slides_list = script_data.get("slides")
    narration = str(script_data.get("narration", "")).strip()
    if not narration and isinstance(raw_slides_list, list):
        narration = "\n\n".join(
            str(s.get("narration", "")).strip()
            for s in raw_slides_list
            if isinstance(s, dict) and str(s.get("narration", "")).strip()
        )
    if not narration:
        raise RuntimeError("Gemini returned no narration; refusing to create a silent video.")

    youtube_title = str(script_data.get("youtube_title") or study_title).strip()[:100]
    alt_youtube_title = str(script_data.get("alt_youtube_title") or "").strip()[:100]
    if not alt_youtube_title or alt_youtube_title.casefold() == youtube_title.casefold():
        alt_youtube_title = (
            f"{study_title} | {study_scripture}"[:100]
            if (study_scripture and study_title.casefold() != youtube_title.casefold())
            else f"The Hidden Truth in {study_scripture or study_title}"[:100]
        )

    youtube_description = str(
        script_data.get("youtube_description")
        or f"{study_title}\n\nScripture: {study_scripture}\n\nA Bible study devotional."
    ).strip()
    if is_short and parent_study_url and parent_study_url not in youtube_description:
        youtube_description = f"{youtube_description}\n\nWatch the full study: {parent_study_url}"
    card_subtitle = str(script_data.get("card_subtitle") or study_scripture).strip()

    slides_data = normalize_storyboard_slides(
        raw_slides=raw_slides_list,
        full_narration=narration,
        title=study_title,
        scripture=study_scripture,
        subtitle=card_subtitle,
        summary=study_summary,
        is_short_video=is_short,
    )
    print(f"Prepared {len(slides_data)}-slide storyboard for smooth Ken Burns transitions.")

    slide_narrations = [s["narration"] for s in slides_data if s.get("narration")]
    if len(slide_narrations) == len(slides_data):
        narration = "\n\n".join(slide_narrations)

    raw_hook = str(script_data.get("thumbnail_hook") or "").strip().upper().rstrip(".!?:;,")
    hook_words = raw_hook.split()
    if not hook_words:
        hook_words = study_title.upper().split()[:4] or ["BIBLE", "STUDY"]
    elif len(hook_words) > 4:
        hook_words = hook_words[:4]
    thumbnail_hook = " ".join(hook_words)

    raw_alt_hook = str(script_data.get("alt_thumbnail_hook") or "").strip().upper().rstrip(".!?:;,")
    alt_hook_words = raw_alt_hook.split()
    if not alt_hook_words:
        alt_hook_words = ["TRUTH", "THAT", "SETS", "FREE"]
    elif len(alt_hook_words) > 4:
        alt_hook_words = alt_hook_words[:4]
    alt_thumbnail_hook = " ".join(alt_hook_words)
    if alt_thumbnail_hook == thumbnail_hook:
        alt_thumbnail_hook = "THE KINGDOM SHIFT"

    print(
        f"A/B Variants Ready -> Primary: '{youtube_title}' [{thumbnail_hook}] | "
        f"Variant B: '{alt_youtube_title}' [{alt_thumbnail_hook}]"
    )

    social_post_body = str(script_data.get("social_post") or "").strip()
    if not social_post_body:
        social_post_body = build_fallback_social_post(
            study_title, study_scripture, study_details, study_summary
        )

    # Synthesize voiceover & capture WordBoundary timings
    selected_voice = voice_choice or "en-PH-JamesNeural"
    print(f"Selected Voice Style -> voice='{selected_voice}', rate='{speech_rate}'")
    voice_path = f"voiceover_r{target_row}.mp3"
    word_timings, cleaned_narration_text = asyncio.run(
        synthesize_voiceover(
            narration,
            voice_path,
            voice_name=selected_voice,
            speech_rate=speech_rate,
        )
    )

    # Generate Primary + Variant B 1280x720 YouTube thumbnails
    theme_colors = PALETTES.get(visual_theme, PALETTES["navy_gold"])
    thumbnail_path = f"youtube_thumbnail_r{target_row}.jpg"
    alt_thumbnail_path = f"youtube_thumbnail_alt_r{target_row}.jpg"
    make_youtube_thumbnail(
        output_path=thumbnail_path,
        hook_text=thumbnail_hook,
        scripture_text=study_scripture,
        background_path=local_background,
        theme_name=visual_theme,
    )
    make_youtube_thumbnail(
        output_path=alt_thumbnail_path,
        hook_text=alt_thumbnail_hook,
        scripture_text=study_scripture,
        background_path=local_background,
        theme_name=visual_theme,
    )

    # Assemble multi-slide Ken Burns video, burned-in captions & ducked audio
    video_path = f"bible_study_video_r{target_row}.mp4"
    voice_clip = None
    music_clip = None
    final_audio = None
    base_slides_clip = None
    individual_slide_clips = []
    caption_overlay_clips = []
    video_clip = None

    try:
        voice_clip = AudioFileClip(voice_path)
        duration = max(voice_clip.duration + 1.5, 5.0)
        audio_layers = [voice_clip]

        mix_gain, mix_label = resolve_mix_level(mix_level_raw)
        if mix_gain <= 0.0:
            print(f"Mix Level is '{mix_label}'; rendering voice-only audio without background music.")
        elif local_music and os.path.isfile(local_music):
            try:
                music_clip = AudioFileClip(local_music)
                music_ducked = build_ducked_music_track(
                    raw_music_clip=music_clip,
                    total_duration=duration,
                    base_gain=mix_gain,
                    word_events=word_timings,
                    voice_duration=voice_clip.duration,
                    duck_ratio=0.45,
                    ramp_sec=0.18,
                )
                audio_layers.append(music_ducked)
            except Exception as exc:
                print(f"WARNING: Background music could not be added: {exc}")

        final_audio = CompositeAudioClip(audio_layers).set_duration(duration)
        card_w, card_h = (1080, 1920) if is_short else (1920, 1080)

        base_slides_clip, individual_slide_clips = build_animated_slide_clips(
            slides=slides_data,
            out_w=card_w,
            out_h=card_h,
            background_path=local_background,
            word_events=word_timings,
            total_duration=duration,
            study_title=study_title,
            study_scripture=study_scripture,
            card_subtitle=card_subtitle,
            theme_colors=theme_colors,
            is_short_video=is_short,
        )

        phrase_cues = build_phrase_cues(
            word_timings,
            cleaned_narration_text,
            voice_clip.duration,
            is_short_video=is_short,
        )
        caption_overlay_clips = build_caption_clips(
            phrase_cues,
            card_w,
            card_h,
            theme_colors=theme_colors,
            is_short_video=is_short,
        )

        if caption_overlay_clips:
            video_clip = CompositeVideoClip(
                [base_slides_clip] + caption_overlay_clips,
                size=(card_w, card_h),
            ).set_duration(duration).set_audio(final_audio)
        else:
            video_clip = base_slides_clip.set_audio(final_audio)

        print(
            f"Rendering {video_path} ({duration:.1f}s) with {len(slides_data)} Ken Burns slides, "
            "burned-in captions & audio ducking..."
        )
        video_clip.write_videofile(
            video_path,
            fps=30,
            codec="libx264",
            audio_codec="aac",
            preset="medium",
            threads=2,
            temp_audiofile=f"video_temp_audio_r{target_row}.m4a",
            remove_temp=True,
            logger="bar",
        )
    finally:
        for c_clip in caption_overlay_clips:
            try:
                c_clip.close()
            except Exception:
                pass
        for s_clip in individual_slide_clips:
            try:
                s_clip.close()
            except Exception:
                pass
        if video_clip is not None:
            video_clip.close()
        if base_slides_clip is not None:
            base_slides_clip.close()
        if final_audio is not None:
            final_audio.close()
        if music_clip is not None:
            music_clip.close()
        if voice_clip is not None:
            voice_clip.close()

    if not os.path.isfile(video_path) or os.path.getsize(video_path) < 10_000:
        raise RuntimeError("Video render did not produce a valid MP4 file.")

    # Enhancement #1: "Continue the Study" Description Bridge (same-category Devotional auto-linker)
    continue_study_line = ""
    if related_dev_url:
        cat_badge = f" ({study_category})" if study_category else ""
        continue_study_line = f"📖 Continue the Study{cat_badge}: {related_dev_title}\n{related_dev_url}"
        if related_dev_url not in youtube_description:
            youtube_description = f"{youtube_description}\n\n{continue_study_line}"
        print(f"Linked 'Continue the Study' bridge -> '{related_dev_title}' ({related_dev_url}).")

    # Build exact 0:00 YouTube Chapters from actual rendered slide durations (matching fast-cut Slide 1)
    crossfade_sec = 0.75 if (len(slides_data) > 1 and duration > len(slides_data) * 2.5) else 0.0
    fast_cut = (not is_short and len(slides_data) >= 3)
    slide_durations = compute_slide_durations(
        slides_data,
        word_timings,
        duration,
        crossfade_sec=crossfade_sec,
        fast_cut_hook=fast_cut,
    )
    if not is_short and len(slides_data) >= 3:
        chapter_lines = ["⏱️ Chapters:"]
        cursor_sec = 0.0
        for idx, (s_info, s_dur) in enumerate(zip(slides_data, slide_durations)):
            mins = int(cursor_sec) // 60
            secs = int(cursor_sec) % 60
            chapter_label = str(s_info.get("heading") or s_info.get("kicker") or f"Part {idx + 1}").strip()
            chapter_lines.append(f"{mins}:{secs:02d} {chapter_label}")
            cursor_sec += max(0.0, s_dur - (crossfade_sec if idx > 0 else 0.0))
        chapters_block = "\n".join(chapter_lines)
        if "0:00" not in youtube_description:
            youtube_description = f"{youtube_description}\n\n{chapters_block}"

    # Match selected tags strictly against the 'TagLibrary' database
    study_context_blob = f"{study_title} {study_summary} {study_details} {study_category}"
    final_tags = select_tags_from_library(
        raw_selected_tags=script_data.get("youtube_tags"),
        study_text=study_context_blob,
        max_tags=14,
        max_total_chars=460,
    )
    print(f"Selected {len(final_tags)} TagLibrary tags: {final_tags}")

    # Upload to YouTube as Unlisted for review, set thumbnail, playlist & Question-First comment + reply seed
    video_body = {
        "snippet": {
            "title": youtube_title,
            "description": youtube_description,
            "categoryId": "22",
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

    if os.path.isfile(thumbnail_path):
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

    youtube_url = f"https://www.youtube.com/watch?v={video_id}"
    # Sync in-memory status before playlist routing so the playlist episode catalog includes this study
    study["YouTube URL"] = youtube_url
    study["Video Status"] = "Pending Review"
    playlist_status = assign_video_to_category_playlist(video_id, study_category)

    if is_short and parent_study_url and parent_study_url != youtube_url:
        final_social_post = (
            social_post_body
            if parent_study_url in social_post_body
            else f"{social_post_body}\n\nWatch the full study: {parent_study_url}"
        )
        comment_body = format_question_first_comment(
            final_social_post,
            fallback_study_title=study_title,
        )
    elif is_short:
        final_social_post = (
            social_post_body
            if youtube_url in social_post_body
            else f"{social_post_body}\n\nWatch this Short: {youtube_url}"
        )
        comment_body = format_question_first_comment(
            social_post_body,
            fallback_study_title=study_title,
        )
    else:
        final_social_post = (
            social_post_body
            if youtube_url in social_post_body
            else f"{social_post_body}\n\nWatch the full study: {youtube_url}"
        )
        comment_body = format_question_first_comment(
            social_post_body,
            fallback_study_title=study_title,
            continue_study_block=continue_study_line,
        )

    reply_seed_body = build_reply_seed_text(
        study_title=study_title,
        study_scripture=study_scripture,
        is_short=is_short,
        parent_study_url=parent_study_url,
        related_dev_title=related_dev_title,
        related_dev_url=related_dev_url,
    )
    comment_status = post_youtube_comment(video_id, comment_body, reply_seed_text=reply_seed_body)

    sheet_updates = [
        {"range": gspread.utils.rowcol_to_a1(target_row, YOUTUBE_URL_COL), "values": [[youtube_url]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, STATUS_COL), "values": [["Pending Review"]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, SOCIAL_POST_COL), "values": [[final_social_post]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, COMMENT_STATUS_COL), "values": [[comment_status]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, PLAYLIST_STATUS_COL), "values": [[playlist_status]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, ALT_TITLE_COL), "values": [[alt_youtube_title]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, ALT_HOOK_COL), "values": [[alt_thumbnail_hook]]},
    ]
    if used_music_file_id:
        sheet_updates.append(
            {"range": gspread.utils.rowcol_to_a1(target_row, MUSIC_TRACK_COL), "values": [[used_music_file_id]]}
        )
    if used_bg_file_id:
        sheet_updates.append(
            {"range": gspread.utils.rowcol_to_a1(target_row, BG_IMAGE_COL), "values": [[used_bg_file_id]]}
        )

    sheets_call_with_retry(sheet.batch_update, sheet_updates)

    # Keep remaining in-memory study fields synced for immediate child Short parent-title resolution
    study["Social Post"] = final_social_post
    study["Comment Status"] = comment_status
    study["Playlist Status"] = playlist_status
    study["Alt Title"] = alt_youtube_title
    study["Alt Thumbnail Hook"] = alt_thumbnail_hook
    if used_music_file_id:
        study["Music Track"] = used_music_file_id
    if used_bg_file_id:
        study["Background Image"] = used_bg_file_id

    print(f"Uploaded video as Unlisted (Pending Review): {youtube_url}")
    print(
        f"Row {target_row} updated -> Comment: '{comment_status}' | Playlist: '{playlist_status}'."
    )

    try:
        send_review_notification(
            target_row,
            study_title,
            youtube_url,
            scheduled_sast=study_scheduled_sast,
            social_post=final_social_post,
            comment_status=comment_status,
            playlist_status=playlist_status,
            is_short_video=is_short,
            parent_study_url=parent_study_url,
            parent_study_title=parent_study_title,
            alt_title=alt_youtube_title,
            alt_thumbnail_hook=alt_thumbnail_hook,
        )
    except Exception as exc:
        print(f"WARNING: Video uploaded, but review email failed: {exc}")

    print(f"Completed successfully for spreadsheet row {target_row}.")
    return youtube_url, is_short


# --- 6. SELECT THE EARLIEST READY STUDY & IMMEDIATELY CHAIN 2 LINKED SHORTS ---
ready_rows = []
for row_number, row in enumerate(records, start=2):
    if str(value_from_row(row, "Video Status")).strip().casefold() == "ready":
        schedule_text = str(value_from_row(row, "Scheduled Date")).strip()
        ready_rows.append((schedule_text or "9999-12-31T23:59:59+02:00", row_number, row))

if not ready_rows:
    print("No rows marked Ready or Approved. Nothing to do.")
    sys.exit(0)

ready_rows.sort(key=lambda item: item[0])
_, target_row, study = ready_rows[0]

parent_youtube_url, rendered_is_short = render_and_stage_row(target_row, study)

# If a full-length Devotional was just rendered, immediately generate and render its
# 2 linked Micro-Seed Shorts while the Devotional is Unlisted so all 3 can be linked & reviewed together.
if not rendered_is_short:
    try:
        parent_sched = str(value_from_row(study, "Scheduled Date")).strip()
        child_shorts = create_shorts_spinoff_micro_seed(
            parent_row_number=target_row,
            parent_row=study,
            parent_youtube_url=parent_youtube_url,
            parent_scheduled_iso=parent_sched,
        )
        for idx, (child_row_num, child_study) in enumerate(child_shorts, start=1):
            print(
                f"Immediately rendering linked Micro-Seed Short {idx}/{len(child_shorts)} on Row {child_row_num} "
                f"while Row {target_row} is Unlisted..."
            )
            render_and_stage_row(child_row_num, child_study)
    except Exception as child_exc:
        print(
            f"WARNING: Devotional Row {target_row} succeeded, but immediate Micro-Seed Shorts "
            f"generation/render encountered an error: {child_exc}"
        )
