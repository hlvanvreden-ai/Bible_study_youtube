import html
import json
import re
import textwrap
import uuid
from datetime import datetime, timedelta

import sheets_drive
from config_clients import (
    FORMAT_CONFIG,
    SAST_TZ,
    generate_with_fallback,
    parse_json_response,
    resolve_format_key,
    sheet,
    sheets_call_with_retry,
)

VALID_TEACHING_LAYOUTS = {
    "standard",
    "chapter_divider",
    "scripture_card",
    "word_study",
    "study_points",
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
    max_slides=6,
):
    """
    Validate and normalize Gemini's multi-slide list, preserving layout metadata
    ('layout', 'bullets', 'term') for Teaching slides and falling back gracefully.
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
        for idx, item in enumerate(raw_slides[:max_slides]):
            if not isinstance(item, dict):
                continue
            s_kicker = re.sub(r"[*_#`~<>]", "", str(item.get("kicker", "")).strip()).upper()
            s_heading = re.sub(r"[*_#`~<>]", "", str(item.get("heading", "")).strip())
            s_body = re.sub(r"[*_#`~<>]", "", str(item.get("body", "")).strip())
            s_narr = re.sub(r"[*_#`~<>]", "", str(item.get("narration", "")).strip())
            s_layout = str(item.get("layout", "standard")).strip().lower()
            if s_layout not in VALID_TEACHING_LAYOUTS:
                s_layout = "standard"
            s_term = re.sub(r"[*_#`~<>]", "", str(item.get("term", "")).strip())
            raw_bullets = item.get("bullets")
            s_bullets = []
            if isinstance(raw_bullets, list):
                for b in raw_bullets[:3]:
                    b_clean = re.sub(r"[*_#`~<>]", "", str(b or "").strip())
                    if b_clean:
                        s_bullets.append(b_clean)

            if not s_heading and not s_body:
                continue
            cleaned.append({
                "kicker": s_kicker or ("TODAY'S FOCUS" if idx == 0 else f"PART {idx + 1}"),
                "heading": s_heading or title,
                "body": s_body or subtitle or scripture or summary[:140],
                "narration": s_narr,
                "layout": s_layout,
                "term": s_term,
                "bullets": s_bullets,
                "teaching_goal": str(item.get("teaching_goal", "")).strip(),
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
            "layout": "standard",
            "term": "",
            "bullets": [],
            "teaching_goal": "",
        })
    return fallback_slides


def _finalize_packaging_fields(
    script_data,
    study_title,
    study_scripture,
    study_details,
    study_summary,
    is_short=False,
    parent_study_url="",
):
    """Extract and sanitize titles, A/B hooks, description, subtitle, and social post."""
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
        or f"{study_title}\n\nScripture: {study_scripture}\n\nA Bible study teaching."
    ).strip()
    if is_short and parent_study_url and parent_study_url not in youtube_description:
        youtube_description = f"{youtube_description}\n\nWatch the full study: {parent_study_url}"

    card_subtitle = str(script_data.get("card_subtitle") or study_scripture).strip()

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
    }


# --- SINGLE-PASS GENERATOR (SHORT & DEVOTIONAL) ---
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
    """Generate complete script, slide storyboard, and packaging for Short or Devotional."""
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
  * "kicker": short uppercase label (2 to 4 words) tailored specifically to the Creative Brief / Slide Breakdown.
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

    pkg = _finalize_packaging_fields(
        script_data=script_data,
        study_title=study_title,
        study_scripture=study_scripture,
        study_details=study_details,
        study_summary=study_summary,
        is_short=is_short,
        parent_study_url=parent_study_url,
    )

    slides_data = normalize_storyboard_slides(
        raw_slides=raw_slides_list,
        full_narration=narration,
        title=study_title,
        scripture=study_scripture,
        subtitle=pkg["card_subtitle"],
        summary=study_summary,
        is_short_video=is_short,
        max_slides=6,
    )
    print(f"Prepared {len(slides_data)}-slide storyboard for smooth Ken Burns transitions.")

    slide_narrations = [s["narration"] for s in slides_data if s.get("narration")]
    if len(slide_narrations) == len(slides_data):
        narration = "\n\n".join(slide_narrations)

    pkg["slides_data"] = slides_data
    pkg["narration"] = narration
    return pkg


# --- TWO-PASS GENERATOR (8-12 MINUTE TEACHING FORMAT) ---
def generate_teaching_script_package(
    study_title,
    study_category,
    study_scripture,
    study_summary,
    study_details,
    clean_creative_brief,
    slide_breakdown,
    related_dev_title="",
):
    """
    Two-pass Gemini generator for 8-12 minute Bible Teachings (~1,250-1,600 words):
      Pass 1: Packaging + 10-slide pedagogical blueprint with distinct visual layouts.
      Pass 2: Batched narration generation (3-4 slides per call) so scripts stay deep,
              conversational, and uninterrupted without hitting JSON truncation.
    """
    tag_library_entries = sheets_drive.load_tag_library()
    approved_tag_names = [tag for tag, _ in tag_library_entries]
    approved_tags_csv = ", ".join(f'"{t}"' for t in approved_tag_names)
    sample_json_tags = json.dumps(approved_tag_names[:6])

    slide_breakdown_line = (
        f"Custom Slide Breakdown Override (follow this structure closely): {slide_breakdown}\n"
        if slide_breakdown
        else ""
    )

    # --- PASS 1: BLUEPRINT & PACKAGING ---
    pass1_prompt = f"""
You are a seasoned, Christ-centred Bible teacher and YouTube strategist designing an in-depth 8-to-12-minute Bible Teaching video.
In THIS pass (Pass 1), produce the YouTube packaging and a 10-slide instructional blueprint (do NOT write full narration yet).

TEACHING STYLE / CREATIVE BRIEF:
{clean_creative_brief or "Warm, clear, verse-by-verse biblical exposition with practical application."}
{slide_breakdown_line}
Approved TagLibrary Database (choose ONLY from this exact list):
[{approved_tags_csv}]

Default 10-Slide Pedagogical Arc (unless overridden by Custom Slide Breakdown):
1. layout="standard" — Tension Hook & Roadmap (name the real-life struggle + promise what the viewer will learn)
2. layout="chapter_divider" — Historical & Biblical Context (who wrote it, crisis/setting, surrounding verses)
3. layout="scripture_card" — Primary Scripture Anchor (key verse text/reference cleanly framed)
4. layout="study_points" — Verse-by-Verse Exposition Part 1 (2-3 crisp text observations in "bullets")
5. layout="study_points" — Verse-by-Verse Exposition Part 2 (2-3 deeper theological movements in "bullets")
6. layout="word_study" — Original Language / Key Concept Spotlight (put transliterated Hebrew/Greek word + meaning in "term", Latin characters only e.g. "HESED — Covenant Lovingkindness")
7. layout="chapter_divider" — Cross-Reference & Covenant Link (connect Old Testament shadow to Christ / New Covenant)
8. layout="study_points" — Common Misconception vs. Biblical Truth (2 crisp contrast points in "bullets")
9. layout="study_points" — Practical Walkthrough: 3 Concrete Steps (3 actionable steps in "bullets")
10. layout="standard" — Summary Recap, Reflection Question & Closing Prayer

Requirements:
* youtube_title: High-CTR YouTube teaching title (55 to 72 chars) addressing a real spiritual question or struggle, ending with ' | [Primary Scripture]'. No dry academic words ('Framework', 'Methodology', 'Overview').
* alt_youtube_title: Contrasting A/B variant title (55 to 72 chars, ending with ' | [Primary Scripture]').
* thumbnail_hook: 3 to 4 UPPERCASE words, NO punctuation, distinct from youtube_title.
* alt_thumbnail_hook: Contrasting 3 to 4 UPPERCASE words, NO punctuation.
* youtube_description: Searchable 2-sentence hook summarizing the teaching, followed by key Scriptures explored and a short closing prayer.
* youtube_tags: 10 to 14 tags chosen EXCLUSIVELY verbatim from the Approved TagLibrary Database above.
* card_subtitle: Concise 1-sentence core theme under 24 words.
* social_post: Engaging 120-160 word reflection grounded strictly in the Detailed notes, ending with a discussion question and 3-4 hashtags.
* slides: Exactly 10 slide objects (9 to 12 allowed). Each object must have:
  * "kicker": short uppercase label (2 to 4 words)
  * "layout": one of "standard", "chapter_divider", "scripture_card", "word_study", "study_points"
  * "heading": bold slide title (3 to 8 words)
  * "body": concise 1-2 sentence on-screen text (under 28 words, plain text)
  * "term": required for "word_study" layout (Latin transliteration + short gloss, under 42 chars); empty string otherwise
  * "bullets": array of 2 to 3 crisp points (each under 14 words) for "study_points" layout; empty array otherwise
  * "teaching_goal": 1-2 sentence outline telling the scriptwriter what to teach in Pass 2 using ONLY the source notes below
* Stay 100% faithful to the supplied notes and Scriptures. Never invent quotations or outside doctrines.

Study title: {study_title}
Category: {study_category}
Scripture: {study_scripture}
Summary: {study_summary}
Detailed notes: {study_details}

Return only valid JSON:
{{
  "youtube_title": "Compelling Teaching Title | Scripture",
  "alt_youtube_title": "Contrasting Teaching Title | Scripture",
  "youtube_description": "2-sentence searchable hook.\\n\\nScripture references and closing prayer.",
  "youtube_tags": {sample_json_tags},
  "card_subtitle": "Concise core teaching anchor",
  "thumbnail_hook": "3 TO 4 WORD HOOK",
  "alt_thumbnail_hook": "ALT 3 TO 4 WORDS",
  "social_post": "Thought-provoking post ending with a reflection question and hashtags",
  "slides": [
    {{
      "kicker": "THE TENSION",
      "layout": "standard",
      "heading": "Slide 1 Hook Heading",
      "body": "Concise hook promise.",
      "term": "",
      "bullets": [],
      "teaching_goal": "Open with the human tension and preview the three movements of this teaching."
    }}
  ]
}}
"""
    print("Teaching Pass 1/2: Generating 10-slide pedagogical blueprint & packaging...")
    p1_resp = generate_with_fallback(pass1_prompt)
    p1_data = parse_json_response(p1_resp.text)

    pkg = _finalize_packaging_fields(
        script_data=p1_data,
        study_title=study_title,
        study_scripture=study_scripture,
        study_details=study_details,
        study_summary=study_summary,
        is_short=False,
    )

    slides_data = normalize_storyboard_slides(
        raw_slides=p1_data.get("slides"),
        full_narration=study_summary or study_title,
        title=study_title,
        scripture=study_scripture,
        subtitle=pkg["card_subtitle"],
        summary=study_summary,
        is_short_video=False,
        max_slides=12,
    )
    total_slides = len(slides_data)
    print(f"Teaching Pass 1 complete: {total_slides} slides structured across mixed visual layouts.")

    # --- PASS 2: BATCHED SECTION-BY-SECTION NARRATION ---
    batch_size = 3
    prev_closing_sentence = ""
    outro_bridge_instruction = (
        f"Right after the closing prayer on the FINAL slide, add a warm 1-sentence Spoken Outro Bridge "
        f"inviting viewers to continue their study in '{related_dev_title}', linked in the description "
        f"(never read a raw URL aloud)."
        if related_dev_title
        else ""
    )

    for start_idx in range(0, total_slides, batch_size):
        end_idx = min(start_idx + batch_size, total_slides)
        batch_slides = slides_data[start_idx:end_idx]
        batch_num = (start_idx // batch_size) + 1
        total_batches = (total_slides + batch_size - 1) // batch_size

        slide_specs = []
        for offset, s in enumerate(batch_slides):
            s_num = start_idx + offset + 1
            if s_num == 1:
                word_target = "35-50 words (~14-18 seconds): gripping tension hook + 1-sentence roadmap, no generic greetings"
            elif s_num == total_slides:
                word_target = f"120-155 words: clear summary recap, reflection question for the comments, and a warm closing prayer. {outro_bridge_instruction}"
            elif s.get("layout") == "chapter_divider":
                word_target = "100-135 words: orient the listener to this new section and teach the context/connection clearly"
            else:
                word_target = "135-175 words: rich, clear, conversational verse-by-verse teaching unpacked with warmth and clarity"

            slide_specs.append({
                "slide_number": s_num,
                "kicker": s["kicker"],
                "layout": s["layout"],
                "heading": s["heading"],
                "on_screen_body": s["body"],
                "word_study_term": s.get("term", ""),
                "bullets": s.get("bullets", []),
                "teaching_goal": s.get("teaching_goal", ""),
                "word_target": word_target,
            })

        continuity_line = (
            f"Previous section ended with: \"{prev_closing_sentence}\"\n"
            f"Flow seamlessly from that thought without repeating it."
            if prev_closing_sentence
            else "This is the opening section of the teaching—begin immediately with the tension hook."
        )

        pass2_prompt = f"""
You are a reverent, engaging Christ-centred Bible teacher writing the spoken narration for Slides {start_idx + 1} to {end_idx} (of {total_slides}) of an 8-to-12-minute Teaching video.

Presentation Style: {clean_creative_brief or "Warm, clear, insightful verse-by-verse exposition."}
Continuity: {continuity_line}

Study Source Material (stay 100% faithful to these notes and Scripture references; do not invent quotes or outside doctrines):
Title: {study_title}
Category: {study_category}
Scripture: {study_scripture}
Summary: {study_summary}
Detailed Notes: {study_details}

Slides to Script in This Batch:
{json.dumps(slide_specs, indent=2)}

Rules:
* Write natural spoken teaching prose only—NO stage directions, NO bullet symbols, NO Markdown, NO slide numbers spoken aloud.
* Every slide MUST have at least 40 words so YouTube chapter markers stay >= 10 seconds and pacing feels authoritative.
* Use clear rhetorical transitions ("Notice what happens next...", "Pause and look closely at that word...", "Here is where we often miss it...") so listeners stay engaged past the 6-minute mark.
* Return ONLY valid JSON mapping each slide_number in this batch to its spoken narration string.

Return JSON format:
{{
  "narrations": [
    {{
      "slide_number": {start_idx + 1},
      "narration": "Full natural spoken teaching prose for slide {start_idx + 1}..."
    }}
  ]
}}
"""
        print(f"Teaching Pass 2/2 (Batch {batch_num}/{total_batches}): Scripting slides {start_idx + 1}-{end_idx}...")
        batch_map = {}
        try:
            p2_resp = generate_with_fallback(pass2_prompt, max_attempts=5)
            p2_data = parse_json_response(p2_resp.text)
            for entry in p2_data.get("narrations", []):
                if isinstance(entry, dict) and entry.get("slide_number") is not None:
                    n_text = re.sub(r"[*_#`~<>]", "", str(entry.get("narration") or "").strip())
                    if n_text:
                        batch_map[int(entry["slide_number"])] = n_text
        except Exception as exc:
            print(f"WARNING: Teaching Pass 2 batch {batch_num} failed ({exc}); using blueprint text fallback.")

        for offset, s in enumerate(batch_slides):
            s_num = start_idx + offset + 1
            narr_text = batch_map.get(s_num, "").strip()
            if not narr_text:
                bullet_blob = " ".join(s.get("bullets") or [])
                narr_text = f"{s['heading']}. {s['body']} {bullet_blob}".strip()
            s["narration"] = narr_text
            sentences = [seg.strip() for seg in re.split(r"(?<=[.!?])\s+", narr_text) if seg.strip()]
            if sentences:
                prev_closing_sentence = sentences[-1]

    full_narration = "\n\n".join(s["narration"] for s in slides_data if s.get("narration"))
    total_words = len(full_narration.split())
    print(f"Teaching Pass 2 complete: {total_words} spoken words across {total_slides} slides.")

    pkg["slides_data"] = slides_data
    pkg["narration"] = full_narration
    return pkg


# --- AUTOMATED SHORTS SPINOFF ("MICRO-SEED": 2 FOR DEVOTIONAL, 3 FOR TEACHING) ---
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


def build_fallback_micro_seeds(title, scripture, summary, details_html, parent_url, count=2):
    """Deterministic fallback Micro-Seed Shorts if Gemini extraction is unavailable."""
    plain_details = re.sub(r"<[^>]+>", " ", str(details_html or ""))
    plain_details = re.sub(r"\s+", " ", html.unescape(plain_details)).strip()
    sentences = [s.strip() + "." for s in plain_details.split(".") if s.strip()]
    s1 = sentences[0] if sentences else str(summary or title).strip()
    s2 = sentences[1] if len(sentences) > 1 else str(summary or title).strip()
    s3 = sentences[2] if len(sentences) > 2 else str(summary or title).strip()

    pool = [
        {
            "angle": "Tension Hook",
            "short_title": f"{title} — Key Tension",
            "short_scripture": scripture,
            "short_summary": s1[:240],
            "short_details": (
                f"<h3>Micro-Seed Focus: The Tension</h3><p>{html.escape(s1)}</p>"
                f"<p>{html.escape(str(summary or '').strip())}</p>"
                f"<p>Watch the full study: {html.escape(parent_url)}</p>"
            ),
            "creative_brief": (
                f"45-second Micro-Seed Short (Angle 1: Relatable Tension) distilled from '{title}'. "
                f"Open with the core human struggle and invite viewers to tap the related video link below "
                f"for the full study: {parent_url}"
            ),
        },
        {
            "angle": "Word Study & Breakthrough",
            "short_title": f"{title} — Deeper Insight",
            "short_scripture": scripture,
            "short_summary": s2[:240],
            "short_details": (
                f"<h3>Micro-Seed Focus: Deeper Insight</h3><p>{html.escape(s2)}</p>"
                f"<p>{html.escape(str(summary or '').strip())}</p>"
                f"<p>Watch the full study: {html.escape(parent_url)}</p>"
            ),
            "creative_brief": (
                f"45-second Micro-Seed Short (Angle 2: Word Study & Breakthrough) distilled from '{title}'. "
                f"Unpack the key biblical breakthrough or Hebrew/Greek insight and invite viewers to tap "
                f"the related video link below for the full study: {parent_url}"
            ),
        },
        {
            "angle": "Practical Application",
            "short_title": f"{title} — Live It Today",
            "short_scripture": scripture,
            "short_summary": s3[:240],
            "short_details": (
                f"<h3>Micro-Seed Focus: Practical Step</h3><p>{html.escape(s3)}</p>"
                f"<p>{html.escape(str(summary or '').strip())}</p>"
                f"<p>Watch the full teaching: {html.escape(parent_url)}</p>"
            ),
            "creative_brief": (
                f"45-second Micro-Seed Short (Angle 3: Practical Application) distilled from '{title}'. "
                f"Give one concrete daily step viewers can practice today and invite them to tap "
                f"the related video link below for the full teaching: {parent_url}"
            ),
        },
    ]
    return pool[:count]


def create_shorts_spinoff_micro_seed(parent_row_number, parent_row, parent_youtube_url, parent_scheduled_iso):
    """
    Extract 2 distinct Micro-Seed Shorts from a Devotional (Days +1, +3)
    or 3 distinct Micro-Seed Shorts from a Teaching (Days +1, +3, +5),
    append them to Sheet1, and return [(new_row_number, new_row_dict), ...].
    """
    parent_format = str(sheets_drive.value_from_row(parent_row, "Video Format", default="Devotional")).strip()
    format_key = resolve_format_key(parent_format)
    target_count = FORMAT_CONFIG[format_key]["spinoff_shorts"]

    if target_count <= 0:
        print(f"Row {parent_row_number} is a Short; skipping Micro-Seed spinoff.")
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

    if len(existing_short_titles) >= target_count:
        status_msg = f"Created ({len(existing_short_titles)} existing Shorts)"
        sheets_call_with_retry(sheet.update_cell, parent_row_number, sheets_drive.SPINOFF_STATUS_COL, status_msg)
        parent_row["Spinoff Status"] = status_msg
        print(f"Micro-Seed Shorts already exist for '{parent_title}'; updated Spinoff Status.")
        return []

    angle_instructions = (
        "- Short 1 ('Tension & Misconception'): Expose a common misconception or relatable spiritual struggle.\n"
        "- Short 2 ('Word Study & Breakthrough'): Unpack a key Hebrew/Greek word study or surprising biblical truth.\n"
        "- Short 3 ('Practical Application'): Give one concrete, memorable action step viewers can live out today."
        if target_count >= 3
        else (
            "- Short 1 ('Tension Hook'): Focus on the relatable human struggle or spiritual trap and point toward the biblical answer.\n"
            "- Short 2 ('Word Study & Breakthrough'): Unpack a specific Hebrew/Greek word study, paradox, or Kingdom truth from the notes."
        )
    )

    print(
        f"Generating {target_count}-Angle Micro-Seed Shorts from {FORMAT_CONFIG[format_key]['label']} "
        f"Row {parent_row_number} ('{parent_title}')..."
    )
    micro_prompt = f"""
You are a reverent, Christ-centred Bible teacher creating {target_count} distinct 45-second YouTube Shorts ("Micro-Seeds") from a single full-length {FORMAT_CONFIG[format_key]['label']}.
Each Short must stand alone and approach the study from a completely different angle:
{angle_instructions}

Rules:
- Stay 100% faithful to the supplied study's theology and Scripture references. Do not invent verses or outside doctrines.
- Keep each Short punchy, clear, and gripping for vertical mobile viewers (~115-130 words when spoken).
- End each Short's creative_brief with an invitation pointing viewers to tap the related video link below for the full teaching: {parent_youtube_url}

Parent Title: {parent_title}
Category: {parent_category}
Scripture: {parent_scripture}
Summary: {parent_summary}
Detailed Notes: {parent_details}

Return only valid JSON with exactly {target_count} items inside "shorts":
{{
  "shorts": [
    {{
      "angle": "Angle Name",
      "short_title": "Curiosity-sparking Short title (under 62 chars)",
      "short_scripture": "Primary anchor verse reference",
      "short_summary": "1-2 sentence core insight",
      "short_details": "<h3>Micro-Seed Focus</h3><p>Concise teaching notes ending with a reference to the full study: {parent_youtube_url}</p>",
      "creative_brief": "45-second Micro-Seed Short: open with the hook, deliver one sharp biblical insight, and invite viewers to tap the related video link below for the full study ({parent_youtube_url})"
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
        print(f"WARNING: Gemini {target_count}-Angle Micro-Seed extraction failed ({exc}); using deterministic fallback.")

    if len(extracted_shorts) < target_count:
        fallback_items = build_fallback_micro_seeds(
            parent_title, parent_scripture, parent_summary, parent_details, parent_youtube_url, count=target_count
        )
        for fb in fallback_items:
            if len(extracted_shorts) >= target_count:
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

    day_offsets = [1, 3, 5][:target_count]
    created_children = []
    summary_tags = []

    for idx, item in enumerate(extracted_shorts[:target_count]):
        angle_label = str(item.get("angle") or f"Angle {idx + 1}").strip()
        short_title = str(item.get("short_title") or f"{parent_title} — {angle_label}").strip()
        if "(short)" not in short_title.casefold():
            short_title = f"{short_title} (Short)"
        short_scripture = str(item.get("short_scripture") or parent_scripture).strip() or parent_scripture
        short_summary = str(item.get("short_summary") or parent_summary).strip() or parent_summary
        short_details = str(item.get("short_details") or "").strip()
        if parent_youtube_url and parent_youtube_url not in short_details:
            short_details += f"\n<p>Watch the full study: {html.escape(parent_youtube_url)}</p>"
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
            f"Queued Micro-Seed Short {idx + 1}/{target_count} ('{short_title}') "
            f"on Row {new_row_number} for {afternoon_iso}."
        )

    spinoff_note = f"Created {len(created_children)} Shorts ({', '.join(summary_tags)})"
    sheets_call_with_retry(sheet.update_cell, parent_row_number, sheets_drive.SPINOFF_STATUS_COL, spinoff_note)
    parent_row["Spinoff Status"] = spinoff_note
    return created_children
