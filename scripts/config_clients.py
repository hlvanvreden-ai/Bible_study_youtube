import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import gspread
from google import genai
from google.genai import types
from google.oauth2.credentials import Credentials as UserCredentials
from google.oauth2.service_account import Credentials as ServiceAccountCredentials
from googleapiclient.discovery import build

# Ensure GitHub Actions logs appear immediately across all modules.
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

# --- 1. ENVIRONMENT SECRETS & SETTINGS ---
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

# --- THREE-TIER VIDEO FORMAT CONFIGURATION ---
FORMAT_CONFIG = {
    "short": {
        "label": "Short",
        "size": (1080, 1920),
        "min_slides": 2,
        "max_slides": 2,
        "default_speech_rate": "-2%",
        "category_id": "22",  # People & Blogs
        "bg_count": 1,
        "spinoff_shorts": 0,
        "duck_ratio": 0.45,
        "default_mix": "Balanced",
        "extra_playlist": "",
    },
    "devotional": {
        "label": "Devotional",
        "size": (1920, 1080),
        "min_slides": 4,
        "max_slides": 5,
        "default_speech_rate": "-6%",
        "category_id": "22",
        "bg_count": 1,
        "spinoff_shorts": 2,
        "duck_ratio": 0.45,
        "default_mix": "Balanced",
        "extra_playlist": "",
    },
    "teaching": {
        "label": "Teaching",
        "size": (1920, 1080),
        "min_slides": 9,
        "max_slides": 12,
        "default_speech_rate": "-1%",
        "category_id": "27",  # Education
        "bg_count": 4,
        "spinoff_shorts": 3,
        "duck_ratio": 0.30,
        "default_mix": "Subtle",
        "extra_playlist": "In-Depth Bible Teachings",
    },
}


def resolve_format_key(raw_format):
    """Map Sheet Column I ('Short', 'Devotional', 'Teaching') to a FORMAT_CONFIG key."""
    val = str(raw_format or "").strip().casefold()
    if "short" in val:
        return "short"
    if any(token in val for token in ("teach", "sermon", "lesson", "deep dive")):
        return "teaching"
    return "devotional"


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

# --- 2. GOOGLE SHEETS, DRIVE, YOUTUBE & GEMINI CLIENTS ---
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

drive_service = build("drive", "v3", credentials=sheets_creds)
yt_creds = UserCredentials.from_authorized_user_info(YOUTUBE_TOKEN_INFO)
youtube = build("youtube", "v3", credentials=yt_creds)
client = genai.Client(api_key=GEMINI_API_KEY)


# --- 3. SHARED RETRY, GEMINI & URL HELPERS ---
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


def discover_available_flash_models():
    discovered = []
    try:
        for model in client.models.list():
            name = getattr(model, "name", "") or ""
            methods = (
                getattr(model, "supported_actions", None)
                or getattr(model, "supported_generation_methods", None)
                or []
            )
            if methods and "generateContent" not in methods:
                continue
            clean_name = name.removeprefix("models/")
            if (
                "flash" in clean_name.lower()
                and "image" not in clean_name.lower()
                and "audio" not in clean_name.lower()
            ):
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
            if any(
                code in message
                for code in (
                    "503",
                    "UNAVAILABLE",
                    "429",
                    "RESOURCE_EXHAUSTED",
                    "500",
                    "INTERNAL",
                    "502",
                    "BAD_GATEWAY",
                )
            ):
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
