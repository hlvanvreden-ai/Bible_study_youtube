import html
import json
import re
import textwrap
import uuid
from datetime import datetime, timedelta

import sheets_drive
from config_clients import (
    SAST_TZ,
    generate_with_fallback,
    parse_json_response,
    sheet,
    sheets_call_with_retry,
)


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


def generate_study_script_package(
    study_title,
    study_category,
    study_scripture,
    study_summary,
    study_details,
    video_format,
    is_short,
    clean_creative_brief,
    slide_breakdown,
    parent_study_url="",
    related_dev_title="",
):
    """
    Generate the complete script, slide storyboard, A/B titles & thumbnail hooks,
    YouTube description, TagLibrary picks, and social post via Gemini.
    """
    tag_library_entries = sheets_drive.load_tag_library()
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

    return {
        "youtube_title": youtube_title,
        "alt_youtube_title": alt_youtube_title,
        "youtube_description": youtube_description,
        "raw_youtube_tags": script_data.get("youtube_tags"),
        "card_subtitle": card_subtitle,
        "thumbnail_hook": thumbnail_hook,
        "alt_thumbnail_hook": alt_thumbnail_hook,
        "social_post_body": social_post_body,
        "slides_data": slides_data,
        "narration": narration,
    }


# --- TWO-ANGLE AUTOMATED SHORTS SPINOFF ("MICRO-SEED") ---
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
        existing_dt = _parse_sast_datetime(sheets_drive.value_from_row(rec, "Scheduled Date"))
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
    Extract TWO distinct 45-second Micro-Seed YouTube Shorts from a full Devotional
    (Angle 1: Tension Hook for Day +1 afternoon; Angle 2: Word Study & Breakthrough
    for Day +3 afternoon), append both to Sheet1, and return a list of
    (new_row_number, new_row_dict) tuples.
    """
    parent_format = str(sheets_drive.value_from_row(parent_row, "Video Format", default="Devotional")).strip()
    if "short" in parent_format.casefold():
        print(f"Row {parent_row_number} is already a Short; skipping Micro-Seed spinoff.")
        return []

    existing_spinoff = str(sheets_drive.value_from_row(parent_row, "Spinoff Status")).strip()
    if existing_spinoff.casefold().startswith("created"):
        print(f"Row {parent_row_number} already has a Micro-Seed spinoff ({existing_spinoff}); skipping.")
        return []

    parent_id = str(sheets_drive.value_from_row(parent_row, "ID")).strip()
    parent_title = str(sheets_drive.value_from_row(parent_row, "Title", default="Untitled Study")).strip()
    parent_category = str(sheets_drive.value_from_row(parent_row, "Category")).strip()
    parent_scripture = str(sheets_drive.value_from_row(parent_row, "Scripture")).strip()
    parent_summary = str(sheets_drive.value_from_row(parent_row, "Summary")).strip()
    parent_details = str(sheets_drive.value_from_row(parent_row, "Details")).strip()
    parent_theme = str(sheets_drive.value_from_row(parent_row, "Visual Theme", default="navy_gold")).strip() or "navy_gold"
    parent_voice = str(sheets_drive.value_from_row(parent_row, "Voice Style")).strip()
    parent_mix = str(sheets_drive.value_from_row(parent_row, "Mix Level", default="Balanced")).strip() or "Balanced"

    title_needle = parent_title.casefold()
    existing_short_titles = []
    for rec in sheets_drive.records:
        rec_fmt = str(sheets_drive.value_from_row(rec, "Video Format")).strip().casefold()
        rec_title = str(sheets_drive.value_from_row(rec, "Title")).strip()
        rec_details = str(sheets_drive.value_from_row(rec, "Details")).strip()
        if "short" in rec_fmt and (
            (title_needle and title_needle in rec_title.casefold())
            or (parent_youtube_url and parent_youtube_url in rec_details)
        ):
            existing_short_titles.append(rec_title)

    if len(existing_short_titles) >= 2:
        status_msg = f"Created ({len(existing_short_titles)} existing Shorts)"
        sheets_call_with_retry(sheet.update_cell, parent_row_number, sheets_drive.SPINOFF_STATUS_COL, status_msg)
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

    id_col = sheets_drive.find_column("ID") or 1
    title_col = sheets_drive.find_column("Title") or 2
    cat_col = sheets_drive.find_column("Category") or 3
    scrip_col = sheets_drive.find_column("Scripture") or 4
    sum_col = sheets_drive.find_column("Summary") or 5
    det_col = sheets_drive.find_column("Details") or 6
    brief_col = sheets_drive.find_column("Creative Brief") or 11
    theme_col = sheets_drive.find_column("Visual Theme") or 13
    voice_col = sheets_drive.find_column("Voice Style") or 14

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
            sheets_drive.records,
            min_days_ahead=day_offsets[idx],
        )

        row_width = max(len(sheets_drive.headers), sheets_drive.SPINOFF_STATUS_COL)
        new_row = [""] * row_width
        new_row[id_col - 1] = str(uuid.uuid4())
        new_row[title_col - 1] = short_title
        new_row[cat_col - 1] = parent_category
        new_row[scrip_col - 1] = short_scripture
        new_row[sum_col - 1] = short_summary
        new_row[det_col - 1] = short_details
        new_row[sheets_drive.STATUS_COL - 1] = "Ready"
        new_row[sheets_drive.SCHEDULE_COL - 1] = afternoon_iso
        new_row[sheets_drive.FORMAT_COL - 1] = "Short"
        new_row[brief_col - 1] = short_brief
        new_row[theme_col - 1] = parent_theme
        new_row[voice_col - 1] = parent_voice
        new_row[sheets_drive.MIX_LEVEL_COL - 1] = parent_mix
        parent_tag = parent_id[:8] if parent_id else f"row-{parent_row_number}"
        new_row[sheets_drive.SPINOFF_STATUS_COL - 1] = f"Micro-Seed ({angle_label}) from Row {parent_row_number} ({parent_tag})"

        new_row_number = len(sheets_drive.records) + 2
        sheets_call_with_retry(sheet.append_row, new_row, value_input_option="USER_ENTERED")

        new_row_dict = {
            sheets_drive.headers[i]: (new_row[i] if i < len(new_row) else "")
            for i in range(len(sheets_drive.headers))
        }
        sheets_drive.records.append(new_row_dict)
        created_children.append((new_row_number, new_row_dict))
        summary_tags.append(f"Row {new_row_number} @ {afternoon_iso}")
        print(
            f"Enhancement #2 complete: Queued Short {idx + 1}/2 ('{short_title}') "
            f"on Row {new_row_number} for {afternoon_iso}."
        )

    spinoff_note = f"Created 2 Shorts ({', '.join(summary_tags)})"
    sheets_call_with_retry(sheet.update_cell, parent_row_number, sheets_drive.SPINOFF_STATUS_COL, spinoff_note)
    parent_row["Spinoff Status"] = spinoff_note
    return created_children
