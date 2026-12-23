import functools
import json
import os
import time

import gspread
from google import genai
from google.genai import types
from google.oauth2.service_account import Credentials as ServiceAccountCredentials

# Ensure GitHub Actions logs appear immediately
print = functools.partial(print, flush=True)

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
SERVICE_ACCOUNT_INFO = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])

DEFAULT_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.1-flash-lite",
]
MODEL_NAMES = [
    name.strip()
    for name in os.environ.get("GEMINI_MODEL_FALLBACKS", ",".join(DEFAULT_MODELS)).split(",")
    if name.strip()
]

# Exact Visual Theme keys supported by PALETTES in scripts/generate_and_publish.py
VALID_VISUAL_THEMES = [
    "navy_gold",
    "forest_cream",
    "burgundy_warm",
    "midnight_amber",
    "royal_purple",
    "olive_parchment",
    "slate_silver",
    "crimson_gold",
    "teal_sand",
    "charcoal_copper",
    "indigo_pearl",
    "cedar_linen",
    "ocean_mist",
]

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
creds = ServiceAccountCredentials.from_service_account_info(
    SERVICE_ACCOUNT_INFO, scopes=SCOPES
)
gc = gspread.authorize(creds)


def sheets_call_with_retry(fn, *args, **kwargs):
    """Retry Google Sheets API calls on 429 quota or transient 5xx errors."""
    for attempt in range(1, 7):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            msg = str(exc)
            if any(code in msg for code in ("429", "Quota exceeded", "500", "502", "503", "504")):
                delay = min(15 * attempt, 75)
                print(f"Sheets API limit ({msg[:80]}); retrying in {delay}s...")
                time.sleep(delay)
                continue
            raise
    return fn(*args, **kwargs)


def value_from_row(row, *possible_names, default=""):
    """Case-insensitive spreadsheet field lookup."""
    lowered = {str(key).strip().casefold(): value for key, value in row.items()}
    for name in possible_names:
        key = name.strip().casefold()
        if key in lowered and lowered[key] is not None:
            return lowered[key]
    return default


sheet = sheets_call_with_retry(gc.open, "Bible study list").sheet1

raw_headers = sheets_call_with_retry(sheet.row_values, 1)
valid_headers = [str(h).strip() for h in raw_headers if str(h).strip()]
records = sheets_call_with_retry(sheet.get_all_records, expected_headers=valid_headers)

print(f"Spreadsheet: {sheet.title}")
print(f"Total rows in sheet: {len(records)}")

# Map header names to their 1-based index for precise column updates
header_map = {str(h).strip().casefold(): idx + 1 for idx, h in enumerate(raw_headers)}

client = genai.Client(api_key=GEMINI_API_KEY)


def discover_available_flash_models():
    """Query the Gemini API for available Flash models supporting generateContent."""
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
                and "tts" not in clean_name.lower()
                and "live" not in clean_name.lower()
            ):
                discovered.append(clean_name)
    except Exception as exc:
        print(f"Warning: could not list Gemini models dynamically: {exc}")
    return discovered


def generate_content_with_fallback(prompt, stage_name):
    """Try active Gemini 3 models; skip 404s immediately and retry transient 503/429 errors."""
    candidates = list(dict.fromkeys(MODEL_NAMES))
    last_error = None
    discovered_checked = False

    attempt = 0
    while attempt < 10:
        if not candidates and not discovered_checked:
            discovered_checked = True
            discovered = discover_available_flash_models()
            if discovered:
                print(f"{stage_name}: discovered available models: {discovered}")
                candidates.extend(discovered)

        if not candidates:
            break

        model_name = candidates.pop(0)
        attempt += 1
        try:
            print(f"{stage_name}: calling {model_name} (attempt {attempt})...")
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
            if not getattr(response, "text", None):
                raise RuntimeError(f"{model_name} returned an empty response.")
            return response
        except Exception as exc:
            last_error = exc
            message = str(exc)
            print(f"{stage_name}: {model_name} failed: {message}")

            # Skip deprecated/missing models immediately
            if "404" in message or "NOT_FOUND" in message:
                continue

            # Backoff & re-queue on temporary overload or rate limits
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
                delay = min(5 * (2 ** min(attempt - 1, 4)), 45)
                print(f"Temporary Gemini error; retrying after {delay}s...")
                time.sleep(delay)
                candidates.append(model_name)
                continue

            raise

    raise RuntimeError(
        f"{stage_name}: all Gemini model attempts failed. Last error: {last_error}"
    )


def generate_missing_metadata(title, scripture, summary, details, existing_brief, needs_theme, needs_breakdown):
    themes_csv = ", ".join(f'"{t}"' for t in VALID_VISUAL_THEMES)
    requested_fields = []
    if needs_theme:
        requested_fields.append(
            f'- visual_theme: Choose EXACTLY ONE palette key from [{themes_csv}] that best matches the mood of this study.'
        )
    if needs_breakdown:
        requested_fields.append(
            '- slide_breakdown: A single pipe-separated line for 4 slides tailored strictly to the Creative Brief '
            '(e.g., "Slide 1: The Common Trap | Slide 2: What Scripture Says | Slide 3: The Shift | Slide 4: Closing Truth").'
        )

    prompt = f"""You are a Christian media producer filling ONLY the missing render fields for a queued Bible study video.

Study Title: {title}
Scripture: {scripture}
Summary: {summary}
Details: {details}
Existing Creative Brief: {existing_brief or "(None — do not invent one)"}

Provide ONLY valid JSON with these requested key(s):
{chr(10).join(requested_fields)}

JSON format:
{{
  "visual_theme": "navy_gold",
  "slide_breakdown": "Slide 1: ... | Slide 2: ... | Slide 3: ... | Slide 4: ..."
}}
"""
    response = generate_content_with_fallback(prompt, f"Metadata '{title}'")
    text = response.text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()
    return json.loads(text)


# Populate missing Visual Theme (and Slide Breakdown ONLY when a manual Creative Brief exists)
# Strictly scoped to 'Ready' rows; never touches Creative Brief, Voice Style, Music Track, or Background Image.
updated_count = 0
for idx, row in enumerate(records, start=2):  # Row 1 is header
    title = str(value_from_row(row, "Title")).strip()
    if not title:
        continue

    status = str(value_from_row(row, "Video Status")).strip().casefold()
    if status != "ready":
        continue

    video_format = str(value_from_row(row, "Video Format", default="Devotional")).strip().casefold()
    is_short = video_format == "short"

    existing_brief = str(value_from_row(row, "Creative Brief")).strip()
    existing_breakdown = str(value_from_row(row, "Slide Breakdown")).strip()
    existing_theme = str(value_from_row(row, "Visual Theme")).strip().lower()

    needs_theme = existing_theme not in VALID_VISUAL_THEMES
    # Only generate a Slide Breakdown if a non-Short row already has a Creative Brief but no breakdown yet
    needs_breakdown = (not is_short) and bool(existing_brief) and (not existing_breakdown)

    if not needs_theme and not needs_breakdown:
        continue

    missing_labels = []
    if needs_theme:
        missing_labels.append("Visual Theme")
    if needs_breakdown:
        missing_labels.append("Slide Breakdown")

    print(f"Preparing metadata for Ready row {idx}: '{title}' (Filling: {missing_labels})")
    scripture = str(value_from_row(row, "Scripture")).strip()
    summary = str(value_from_row(row, "Summary")).strip()
    details = str(value_from_row(row, "Details")).strip()

    try:
        meta = generate_missing_metadata(
            title=title,
            scripture=scripture,
            summary=summary,
            details=details,
            existing_brief=existing_brief,
            needs_theme=needs_theme,
            needs_breakdown=needs_breakdown,
        )

        if needs_theme:
            chosen_theme = str(meta.get("visual_theme", "")).strip().lower()
            if chosen_theme not in VALID_VISUAL_THEMES:
                chosen_theme = "navy_gold"
            theme_col = header_map.get("visual theme")
            if theme_col:
                sheets_call_with_retry(sheet.update_cell, idx, theme_col, chosen_theme)

        if needs_breakdown:
            chosen_breakdown = meta.get("slide_breakdown", "")
            if isinstance(chosen_breakdown, (list, dict)):
                chosen_breakdown = json.dumps(chosen_breakdown, ensure_ascii=False)
            chosen_breakdown = str(chosen_breakdown).strip()
            breakdown_col = header_map.get("slide breakdown")
            if breakdown_col and chosen_breakdown:
                sheets_call_with_retry(sheet.update_cell, idx, breakdown_col, chosen_breakdown)

        updated_count += 1
        print(f"Successfully updated Ready row {idx}: '{title}'")
        time.sleep(1)  # Gentle rate limit pause for Gemini & Sheets
    except Exception as e:
        print(f"ERROR generating metadata for '{title}': {e}")

print(f"Preparation phase complete. Updated {updated_count} Ready study/studies.")
