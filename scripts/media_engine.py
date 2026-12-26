import asyncio
import gc
import os
import re
import shutil
import subprocess
import wave

import edge_tts
import numpy as np
from moviepy.audio.fx.all import audio_fadein, audio_fadeout, audio_loop
from moviepy.editor import (
    AudioFileClip,
    CompositeAudioClip,
    CompositeVideoClip,
    ImageClip,
    VideoClip,
    concatenate_videoclips,
)
from PIL import Image, ImageDraw, ImageFont, ImageOps

from config_clients import MIX_LEVEL_PRESETS, PALETTES, VOICE_FALLBACKS


# --- VOICEOVER SYNTHESIS ---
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

    return " ...\n\n".join(paragraphs)


def normalize_edge_tts_rate(raw_rate, default="-6%"):
    """Normalize a speech-rate string so it always conforms to Edge TTS's signed percentage format."""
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
    """Synthesize MP3 narration with Edge TTS and capture WordBoundary timing events."""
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


# --- PILLOW FONTS, SLIDE LAYOUTS & THUMBNAILS ---
def load_font(size, bold=False):
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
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


def _draw_teaching_layout(
    draw,
    layout_mode,
    slide_info,
    target_w,
    target_h,
    margin_x,
    max_text_width,
    heading_color,
    body_color,
    base_color,
    study_title,
    study_scripture,
    card_subtitle,
):
    """
    Render Teaching-specific slide layouts cleanly inside the upper/mid safe zone
    (y = 0.11*H .. 0.59*H) so burned-in lower-third captions at y = 0.67*H never overlap.
    """
    accent = heading_color
    kicker_text = str(slide_info.get("kicker") or "BIBLE TEACHING").upper().strip()
    heading_text = str(slide_info.get("heading") or study_title).strip()
    body_text = str(slide_info.get("body") or card_subtitle).strip()

    kicker_font = load_font(int(target_w * 0.017), bold=True)
    title_font = load_font(int(target_w * 0.044), bold=True)
    body_font = load_font(int(target_w * 0.027))

    if layout_mode == "chapter_divider":
        cx = target_w // 2
        pill_bbox = draw.textbbox((0, 0), kicker_text, font=kicker_font)
        pill_w = (pill_bbox[2] - pill_bbox[0]) + 54
        pill_h = 48
        pill_y = int(target_h * 0.17)
        draw.rounded_rectangle(
            (cx - pill_w // 2, pill_y, cx + pill_w // 2, pill_y + pill_h),
            radius=24,
            fill=accent,
        )
        draw.text((cx, pill_y + pill_h // 2), kicker_text, font=kicker_font, fill=base_color, anchor="mm")

        big_title_font = load_font(int(target_w * 0.050), bold=True)
        t_lines = wrap_to_width(draw, heading_text, big_title_font, int(target_w * 0.78))[:2]
        y = int(target_h * 0.27)
        for line in t_lines:
            draw.text((cx, y), line, font=big_title_font, fill=heading_color, anchor="ma")
            y += int(big_title_font.size * 1.25)

        rule_y = y + 18
        draw.rounded_rectangle((cx - 110, rule_y, cx + 110, rule_y + 5), radius=3, fill=accent)

        b_lines = wrap_to_width(draw, body_text, body_font, int(target_w * 0.72))[:2]
        y = rule_y + 34
        for line in b_lines:
            draw.text((cx, y), line, font=body_font, fill=body_color, anchor="ma")
            y += int(body_font.size * 1.4)
        return True

    if layout_mode == "scripture_card":
        card_top = int(target_h * 0.15)
        card_bottom = int(target_h * 0.58)
        card_left = margin_x
        card_right = target_w - margin_x
        draw.rounded_rectangle(
            (card_left, card_top, card_right, card_bottom),
            radius=22,
            fill=(10, 16, 28, 195),
            outline=accent,
            width=2,
        )
        # Bold left gold bar inside the Scripture card
        draw.rounded_rectangle(
            (card_left + 18, card_top + 22, card_left + 28, card_bottom - 22),
            radius=5,
            fill=accent,
        )

        inner_x = card_left + 56
        inner_w = (card_right - 44) - inner_x
        draw.text((inner_x, card_top + 30), kicker_text, font=kicker_font, fill=accent)

        verse_font = load_font(int(target_w * 0.032), bold=True)
        v_lines = wrap_to_width(draw, f'"{body_text}"', verse_font, inner_w)[:4]
        y = card_top + 82
        for line in v_lines:
            draw.text((inner_x, y), line, font=verse_font, fill=body_color)
            y += int(verse_font.size * 1.38)

        ref_label = f"— {heading_text or study_scripture}"
        ref_font = load_font(int(target_w * 0.022), bold=True)
        draw.text((inner_x, card_bottom - 62), ref_label, font=ref_font, fill=accent)
        return True

    if layout_mode == "word_study":
        term_text = str(slide_info.get("term") or heading_text).upper().strip()
        box_top = int(target_h * 0.14)
        box_h = 92
        draw.rounded_rectangle(
            (margin_x, box_top, target_w - margin_x, box_top + box_h),
            radius=16,
            fill=(12, 20, 36, 210),
            outline=accent,
            width=3,
        )
        draw.text((margin_x + 28, box_top + 14), kicker_text, font=kicker_font, fill=accent)
        term_font = load_font(int(target_w * 0.028), bold=True)
        draw.text((margin_x + 28, box_top + 44), term_text[:54], font=term_font, fill=body_color)

        y = box_top + box_h + 36
        t_lines = wrap_to_width(draw, heading_text, title_font, max_text_width)[:2]
        for line in t_lines:
            draw.text((margin_x, y), line, font=title_font, fill=heading_color)
            y += int(title_font.size * 1.22)

        y += 18
        b_lines = wrap_to_width(draw, body_text, body_font, max_text_width)[:3]
        for line in b_lines:
            draw.text((margin_x, y), line, font=body_font, fill=body_color)
            y += int(body_font.size * 1.42)
        return True

    if layout_mode == "study_points":
        bullets = [str(b).strip() for b in (slide_info.get("bullets") or []) if str(b).strip()][:3]
        if not bullets:
            return False

        y = int(target_h * 0.13)
        draw.rounded_rectangle((margin_x, y + 6, margin_x + 90, y + 12), radius=3, fill=accent)
        draw.text((margin_x + 110, y - 4), kicker_text, font=kicker_font, fill=accent)

        y += 42
        sp_title_font = load_font(int(target_w * 0.040), bold=True)
        for line in wrap_to_width(draw, heading_text, sp_title_font, max_text_width)[:2]:
            draw.text((margin_x, y), line, font=sp_title_font, fill=heading_color)
            y += int(sp_title_font.size * 1.22)

        y += 22
        bullet_font = load_font(int(target_w * 0.024))
        badge_font = load_font(int(target_w * 0.019), bold=True)
        for idx, pt in enumerate(bullets, start=1):
            badge_r = 22
            bx = margin_x + badge_r
            by = y + badge_r
            draw.ellipse((bx - badge_r, by - badge_r, bx + badge_r, by + badge_r), fill=accent)
            draw.text((bx, by), str(idx), font=badge_font, fill=base_color, anchor="mm")

            pt_x = margin_x + 64
            pt_lines = wrap_to_width(draw, pt, bullet_font, max_text_width - 64)[:2]
            pt_y = y + 4
            for pl in pt_lines:
                draw.text((pt_x, pt_y), pl, font=bullet_font, fill=body_color)
                pt_y += int(bullet_font.size * 1.32)
            y = max(pt_y + 14, y + 64)
            if y > int(target_h * 0.56):
                break
        return True

    return False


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
    footer_tag="BIBLE STUDY",
):
    """
    Prepare two pre-rendered layers per slide:
    1. bg_canvas: supersampled background PIL Image with per-slide atmospheric tinting.
    2. fg_rgba: static transparent RGBA overlay for the frame, layout text, and slide counter.
    """
    bg_rgb, heading_color, body_color = theme_colors
    hi_w = int(round(target_w * zoom_margin_ratio))
    hi_h = int(round(target_h * zoom_margin_ratio))
    base_color = tuple(int(channel) for channel in bg_rgb)

    tint_overlays = [
        (10, 16, 30, 122),
        (24, 18, 10, 118),
        (12, 22, 28, 122),
        (20, 14, 24, 120),
        (8, 12, 22, 130),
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

    layout_mode = str(slide_info.get("layout") or "standard").strip().lower()
    drew_custom_layout = False
    if not is_short_video and layout_mode != "standard":
        drew_custom_layout = _draw_teaching_layout(
            draw=draw,
            layout_mode=layout_mode,
            slide_info=slide_info,
            target_w=target_w,
            target_h=target_h,
            margin_x=margin_x,
            max_text_width=max_text_width,
            heading_color=heading_color,
            body_color=body_color,
            base_color=base_color,
            study_title=study_title,
            study_scripture=study_scripture,
            card_subtitle=card_subtitle,
        )

    if not drew_custom_layout:
        kicker_font = load_font(int(target_w * (0.024 if is_short_video else 0.018)), bold=True)
        title_font = load_font(int(target_w * (0.046 if is_short_video else 0.048)), bold=True)
        subtitle_font = load_font(int(target_w * (0.034 if is_short_video else 0.031)))

        kicker_text = str(slide_info.get("kicker") or "BIBLE STUDY").upper().strip()
        heading_text = str(slide_info.get("heading") or study_title).strip()
        body_text = str(slide_info.get("body") or card_subtitle).strip()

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

    scripture_font = load_font(int(target_w * 0.022))
    footer_font = load_font(int(target_w * 0.018))
    scripture_text = study_scripture or "A Bible Study"

    scripture_y = int(target_h * 0.81)
    for line in wrap_to_width(draw, scripture_text, scripture_font, max_text_width)[:2]:
        draw.text((margin_x, scripture_y), line, font=scripture_font, fill=heading_color)
        scripture_y += int(scripture_font.size * 1.4)

    footer_y = int(target_h * 0.90)
    footer_left = f"{study_title[:44].upper()}  •  {footer_tag}"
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
    """Align slide durations to spoken narration paragraphs via WordBoundary timings."""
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


def make_ken_burns_slide_clip(
    bg_pil_img,
    fg_rgba_arr,
    out_w,
    out_h,
    slide_duration,
    slide_index=0,
    fade_in_sec=0.0,
    fade_out_sec=0.0,
):
    """Apply smooth sub-pixel Ken Burns zoom + pan with optional fade transitions."""
    hi_w, hi_h = bg_pil_img.size
    max_dx = max(0.0, float(hi_w - out_w))
    max_dy = max(0.0, float(hi_h - out_h))

    pan_patterns = [
        (0.20, 0.30),
        (0.80, 0.35),
        (0.30, 0.70),
        (0.75, 0.65),
        (0.50, 0.25),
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

        fade_factor = 1.0
        if fade_in_sec > 0.0 and t < fade_in_sec:
            fade_factor = min(fade_factor, max(0.0, t / fade_in_sec))
        if fade_out_sec > 0.0 and t > (slide_duration - fade_out_sec):
            fade_factor = min(fade_factor, max(0.0, (slide_duration - t) / fade_out_sec))
        if fade_factor < 1.0:
            blended = blended * fade_factor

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
    """Build timed smooth sub-pixel Ken Burns slides joined by gentle crossfades."""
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
    return combined, clips, durations, crossfade_sec


def make_youtube_thumbnail(output_path, hook_text, scripture_text, background_path="", theme_name="navy_gold"):
    """Render a high-contrast 1280x720 YouTube thumbnail (< 2MB JPEG) using Pillow."""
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
    draw.rounded_rectangle((24, 24, width - 24, height - 24), radius=20, outline=t_heading_color, width=4)

    badge_text = (scripture_text or "BIBLE STUDY").upper().strip()
    if len(badge_text) > 34:
        badge_text = badge_text[:31].rsplit(" ", 1)[0] + "..."
    badge_font = load_font(30, bold=True)
    badge_bbox = draw.textbbox((0, 0), badge_text, font=badge_font)
    badge_w = (badge_bbox[2] - badge_bbox[0]) + 56
    badge_h = 54
    badge_x = (width - badge_w) // 2
    badge_y = 78

    draw.rounded_rectangle((badge_x, badge_y, badge_x + badge_w, badge_y + badge_h), radius=27, fill=t_heading_color)
    draw.text((width // 2, badge_y + badge_h // 2), badge_text, font=badge_font, fill=base_color, anchor="mm")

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
    draw.rounded_rectangle(((width - bar_w) // 2, height - 86, (width + bar_w) // 2, height - 78), radius=4, fill=t_heading_color)
    canvas.save(output_path, format="JPEG", quality=88, optimize=True)
    print(f"Generated 1280x720 YouTube thumbnail ('{hook_text}') -> {output_path}")


# --- BURNED-IN LOWER-THIRD CAPTIONS ---
def build_phrase_cues(word_events, fallback_text, total_audio_duration, is_short_video=False):
    """Group WordBoundary events into readable 4-6 word phrase cues (start_sec, end_sec, text)."""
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

    return caption_clips


# --- MULTI-TRACK AUDIO NORMALIZATION & SPEECH-DRIVEN DUCKING ---
def resolve_mix_level(raw_value):
    """Parse Mix Level from Google Sheets into a base amplitude multiplier."""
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
    """Normalize a MoviePy AudioClip's active RMS loudness to target_dbfs."""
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
        print(f"Normalized soundtrack loudness from {current_dbfs:.1f} dBFS (gain={applied_gain:.2f}x).")
        return clip.volumex(applied_gain)
    except Exception as exc:
        print(f"WARNING: RMS normalization skipped ({exc}); using raw soundtrack level.")
        return clip


def build_speech_intervals(word_events, voice_duration, merge_gap=0.42):
    """Merge consecutive spoken words into continuous speech intervals for smooth ducking."""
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
    """Loop, RMS-normalize, and dynamically duck the background music track around speech."""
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


# --- STANDARD MP4 ASSEMBLY (SHORT & DEVOTIONAL) ---
def render_video_file(
    target_row,
    video_path,
    voice_path,
    local_music,
    local_background,
    mix_level_raw,
    slides_data,
    word_timings,
    cleaned_narration_text,
    study_title,
    study_scripture,
    card_subtitle,
    theme_colors,
    is_short=False,
    duck_ratio=0.45,
):
    """Assemble multi-slide Ken Burns video, captions & ducked music for Short / Devotional."""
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
                    duck_ratio=duck_ratio,
                    ramp_sec=0.18,
                )
                audio_layers.append(music_ducked)
            except Exception as exc:
                print(f"WARNING: Background music could not be added: {exc}")

        final_audio = CompositeAudioClip(audio_layers).set_duration(duration)
        card_w, card_h = (1080, 1920) if is_short else (1920, 1080)

        base_slides_clip, individual_slide_clips, slide_durations, crossfade_sec = build_animated_slide_clips(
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
        print(f"Prepared {len(caption_overlay_clips)} burned-in lower-third caption overlays.")

        if caption_overlay_clips:
            video_clip = (
                CompositeVideoClip([base_slides_clip] + caption_overlay_clips, size=(card_w, card_h))
                .set_duration(duration)
                .set_audio(final_audio)
            )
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

    return duration, slide_durations, crossfade_sec


# --- MEMORY-SAFE SLIDE-BY-SLIDE TEACHING RENDERER (FFMPEG CONCAT + DUCKING) ---
def _get_ffmpeg_bin():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _write_soft_chime_wav(wav_path, sample_rate=44100, duration=0.85):
    """Synthesize a gentle, low-volume warm bell chime for Teaching chapter transitions."""
    t = np.linspace(0.0, duration, int(sample_rate * duration), endpoint=False)
    attack = np.minimum(1.0, t / 0.015)
    decay = np.exp(-4.5 * t)
    tone = (0.72 * np.sin(2.0 * np.pi * 523.25 * t) + 0.28 * np.sin(2.0 * np.pi * 783.99 * t)) * attack * decay
    pcm = np.clip(tone * 0.055 * 32767.0, -32767, 32767).astype(np.int16)
    stereo = np.column_stack((pcm, pcm)).ravel()
    with wave.open(wav_path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(stereo.tobytes())


def _mix_teaching_audio_ffmpeg(ffmpeg_bin, concat_mp4, music_path, out_mp4, total_duration, base_gain, duck_ratio):
    """Mix normalized, sidechain-ducked background music onto the concatenated Teaching MP4 without re-encoding video."""
    fade_out_start = max(0.0, total_duration - 1.8)
    filter_sidechain = (
        f"[0:a]asplit=2[v_out][v_sc];"
        f"[1:a]atrim=0:{total_duration:.3f},asetpts=PTS-STARTPTS,"
        f"loudnorm=I=-18:TP=-1.5:LRA=11,volume={base_gain:.4f},"
        f"afade=t=in:st=0:d=1.0,afade=t=out:st={fade_out_start:.3f}:d=1.8[m_base];"
        f"[m_base][v_sc]sidechaincompress=threshold=0.015:ratio=6:attack=150:release=500[m_duck];"
        f"[v_out][m_duck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
    )
    cmd = [
        ffmpeg_bin, "-y",
        "-i", concat_mp4,
        "-stream_loop", "-1", "-i", music_path,
        "-filter_complex", filter_sidechain,
        "-map", "0:v:0", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        out_mp4,
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode == 0 and os.path.isfile(out_mp4) and os.path.getsize(out_mp4) > 10_000:
        print("Applied FFmpeg sidechain-ducked background music to Teaching video.")
        return

    print(f"WARNING: Sidechain mix failed ({res.stderr[-200:]}); falling back to steady subtle music bed.")
    low_gain = base_gain * duck_ratio
    filter_simple = (
        f"[1:a]atrim=0:{total_duration:.3f},asetpts=PTS-STARTPTS,volume={low_gain:.4f},"
        f"afade=t=in:st=0:d=1.0,afade=t=out:st={fade_out_start:.3f}:d=1.8[m_low];"
        f"[0:a][m_low]amix=inputs=2:duration=first:dropout_transition=0,volume=2.0[aout]"
    )
    cmd_fb = [
        ffmpeg_bin, "-y",
        "-i", concat_mp4,
        "-stream_loop", "-1", "-i", music_path,
        "-filter_complex", filter_simple,
        "-map", "0:v:0", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        out_mp4,
    ]
    res_fb = subprocess.run(cmd_fb, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res_fb.returncode == 0 and os.path.isfile(out_mp4) and os.path.getsize(out_mp4) > 10_000:
        print("Applied fallback subtle background music bed to Teaching video.")
        return

    print("WARNING: Music mix failed; keeping voice-only Teaching audio.")
    shutil.copyfile(concat_mp4, out_mp4)


def render_teaching_video_memory_safe(
    target_row,
    video_path,
    slides_data,
    selected_voice,
    speech_rate,
    local_music,
    background_paths,
    mix_level_raw,
    study_title,
    study_scripture,
    card_subtitle,
    theme_colors,
    duck_ratio=0.30,
):
    """
    Memory-safe slide-by-slide Teaching renderer for 8-15 minute 1080p videos:
      1. Synthesizes Edge-TTS per slide (zero caption drift, exact chapter timestamps).
      2. Renders each slide with its dedicated layout, rotated background, captions & soft chime to disk.
      3. Frees RAM after every slide via clip.close() + gc.collect().
      4. Concatenates slides losslessly via FFmpeg and mixes sidechain-ducked music.
    Returns `(total_duration, slide_durations, 0.0)`.
    """
    card_w, card_h = 1920, 1080
    total_slides = len(slides_data)
    bg_list = [p for p in (background_paths or []) if p and os.path.isfile(p)]
    ffmpeg_bin = _get_ffmpeg_bin()

    temp_files = []
    slide_mp4s = []
    slide_durations = []

    chime_path = f"temp_chime_r{target_row}.wav"
    _write_soft_chime_wav(chime_path)
    temp_files.append(chime_path)

    print(
        f"Starting memory-safe Teaching render: {total_slides} slides, "
        f"{len(bg_list)} rotating background(s), voice='{selected_voice}', rate='{speech_rate}'."
    )

    try:
        for idx, slide_info in enumerate(slides_data):
            slide_narr = str(slide_info.get("narration") or "").strip()
            if not slide_narr:
                slide_narr = f"{slide_info.get('heading') or study_title}. {slide_info.get('body') or ''}".strip()

            voice_p = f"temp_voice_r{target_row}_s{idx:02d}.mp3"
            temp_files.append(voice_p)
            word_timings, cleaned_txt = asyncio.run(
                synthesize_voiceover(
                    slide_narr,
                    voice_p,
                    voice_name=selected_voice,
                    speech_rate=speech_rate,
                )
            )

            bg_path = bg_list[(idx * len(bg_list)) // total_slides] if bg_list else ""
            layout_name = str(slide_info.get("layout") or "standard")
            print(f"Rendering Teaching slide {idx + 1}/{total_slides} [layout={layout_name}]...")

            voice_clip = None
            chime_clip = None
            slide_audio = None
            kb_clip = None
            cap_clips = []
            comp_clip = None
            bg_pil = None
            fg_rgba = None

            try:
                voice_clip = AudioFileClip(voice_p)
                pause_pad = 1.5 if idx == total_slides - 1 else 0.9
                s_dur = max(voice_clip.duration + pause_pad, 4.0)

                audio_layers = [voice_clip]
                if idx > 0 and (layout_name == "chapter_divider" or idx % 3 == 0):
                    chime_clip = AudioFileClip(chime_path).set_start(0.05)
                    audio_layers.append(chime_clip)

                slide_audio = CompositeAudioClip(audio_layers).set_duration(s_dur)

                zoom_ratio = 1.22 if idx == 0 else 1.16
                bg_pil, fg_rgba = render_slide_layers(
                    slide_info=slide_info,
                    slide_index=idx,
                    total_slides=total_slides,
                    target_w=card_w,
                    target_h=card_h,
                    study_title=study_title,
                    study_scripture=study_scripture,
                    card_subtitle=card_subtitle,
                    theme_colors=theme_colors,
                    is_short_video=False,
                    background_path=bg_path,
                    zoom_margin_ratio=zoom_ratio,
                    footer_tag="BIBLE TEACHING",
                )
                kb_clip = make_ken_burns_slide_clip(
                    bg_pil_img=bg_pil,
                    fg_rgba_arr=fg_rgba,
                    out_w=card_w,
                    out_h=card_h,
                    slide_duration=s_dur,
                    slide_index=idx,
                    fade_in_sec=(0.35 if idx > 0 else 0.0),
                    fade_out_sec=(0.35 if idx < total_slides - 1 else 0.55),
                )

                cues = build_phrase_cues(word_timings, cleaned_txt, voice_clip.duration, is_short_video=False)
                cap_clips = build_caption_clips(cues, card_w, card_h, theme_colors=theme_colors, is_short_video=False)

                if cap_clips:
                    comp_clip = (
                        CompositeVideoClip([kb_clip] + cap_clips, size=(card_w, card_h))
                        .set_duration(s_dur)
                        .set_audio(slide_audio)
                    )
                else:
                    comp_clip = kb_clip.set_audio(slide_audio)

                slide_mp4 = f"temp_slide_r{target_row}_{idx:02d}.mp4"
                comp_clip.write_videofile(
                    slide_mp4,
                    fps=24,
                    codec="libx264",
                    audio_codec="aac",
                    audio_fps=44100,
                    preset="fast",
                    threads=2,
                    ffmpeg_params=["-pix_fmt", "yuv420p", "-ac", "2"],
                    temp_audiofile=f"temp_slide_aud_r{target_row}_{idx:02d}.m4a",
                    remove_temp=True,
                    logger=None,
                )
                slide_mp4s.append(slide_mp4)
                temp_files.append(slide_mp4)
                slide_durations.append(s_dur)
                print(f"  -> Slide {idx + 1}/{total_slides} written ({s_dur:.1f}s).")
            finally:
                for c in cap_clips:
                    try:
                        c.close()
                    except Exception:
                        pass
                for obj in (comp_clip, kb_clip, slide_audio, chime_clip, voice_clip):
                    if obj is not None:
                        try:
                            obj.close()
                        except Exception:
                            pass
                del bg_pil, fg_rgba
                gc.collect()

        # Concatenate slide MP4s losslessly via FFmpeg concat demuxer
        concat_txt = f"temp_concat_r{target_row}.txt"
        concat_mp4 = f"temp_concat_r{target_row}.mp4"
        temp_files.extend([concat_txt, concat_mp4])

        with open(concat_txt, "w", encoding="utf-8") as cf:
            for sp in slide_mp4s:
                abs_sp = os.path.abspath(sp).replace("'", "'\\''")
                cf.write(f"file '{abs_sp}'\n")

        concat_cmd = [
            ffmpeg_bin, "-y",
            "-f", "concat", "-safe", "0",
            "-i", concat_txt,
            "-c", "copy",
            concat_mp4,
        ]
        c_res = subprocess.run(concat_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if c_res.returncode != 0 or not os.path.isfile(concat_mp4):
            raise RuntimeError(f"FFmpeg concat failed: {c_res.stderr[-300:]}")

        total_duration = sum(slide_durations)
        mix_gain, mix_label = resolve_mix_level(mix_level_raw)
        if mix_gain > 0.0 and local_music and os.path.isfile(local_music):
            _mix_teaching_audio_ffmpeg(
                ffmpeg_bin=ffmpeg_bin,
                concat_mp4=concat_mp4,
                music_path=local_music,
                out_mp4=video_path,
                total_duration=total_duration,
                base_gain=mix_gain,
                duck_ratio=duck_ratio,
            )
        else:
            print(f"Mix Level is '{mix_label}' (or no music); finalizing voice-only Teaching MP4.")
            shutil.copyfile(concat_mp4, video_path)

    finally:
        for tf in temp_files:
            try:
                if os.path.isfile(tf):
                    os.remove(tf)
            except Exception:
                pass
        gc.collect()

    if not os.path.isfile(video_path) or os.path.getsize(video_path) < 10_000:
        raise RuntimeError("Teaching render did not produce a valid MP4 file.")

    print(
        f"Teaching MP4 complete: {video_path} ({total_duration / 60.0:.1f} min across {total_slides} slides)."
    )
    return total_duration, slide_durations, 0.0
