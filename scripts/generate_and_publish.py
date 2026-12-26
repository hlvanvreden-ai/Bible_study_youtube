import asyncio
import re
from datetime import datetime

import gspread

import config_clients
import content_prompts
import media_engine
import sheets_drive
import youtube_ops


def run_approval_notifications():
    """Send Gmail review notifications for all rows currently in Pending Review / Review."""
    sent_count = 0
    for row_number, row in enumerate(sheets_drive.records, start=2):
        status = str(sheets_drive.value_from_row(row, "Video Status")).strip().casefold()
        if status not in ("pending review", "review"):
            continue

        study_title = str(sheets_drive.value_from_row(row, "Title", default="Untitled Study")).strip()
        youtube_url = str(sheets_drive.value_from_row(row, "YouTube URL")).strip()
        scheduled_sast = str(sheets_drive.value_from_row(row, "Scheduled Date")).strip()
        existing_social_post = str(sheets_drive.value_from_row(row, "Social Post")).strip()
        existing_comment_status = str(sheets_drive.value_from_row(row, "Comment Status")).strip()
        existing_playlist_status = str(sheets_drive.value_from_row(row, "Playlist Status")).strip()
        existing_alt_title = str(sheets_drive.value_from_row(row, "Alt Title")).strip()
        existing_alt_hook = str(sheets_drive.value_from_row(row, "Alt Thumbnail Hook")).strip()
        row_is_short = config_clients.resolve_format_key(
            sheets_drive.value_from_row(row, "Video Format")
        ) == "short"
        row_parent_url = (
            config_clients.extract_first_youtube_url(
                sheets_drive.value_from_row(row, "Details"),
                sheets_drive.value_from_row(row, "Creative Brief"),
            )
            if row_is_short
            else ""
        )
        row_parent_title = youtube_ops.find_parent_study_title(row_parent_url) if row_parent_url else ""

        print(f"Sending approval notification for row {row_number}: {study_title}")
        youtube_ops.send_review_notification(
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


def run_stage2_publish_approved():
    """Publish the first Approved row immediately as Public; returns True if a row was processed."""
    for row_number, row in enumerate(sheets_drive.records, start=2):
        status = str(sheets_drive.value_from_row(row, "Video Status")).strip().casefold()
        if status != "approved":
            continue

        row_title = str(sheets_drive.value_from_row(row, "Title", default="Untitled Study")).strip()
        row_category = str(sheets_drive.value_from_row(row, "Category")).strip()
        row_scripture = str(sheets_drive.value_from_row(row, "Scripture")).strip()
        row_fmt_key = config_clients.resolve_format_key(
            sheets_drive.value_from_row(row, "Video Format", default="Devotional")
        )
        row_is_short = (row_fmt_key == "short")
        video_url = str(sheets_drive.value_from_row(row, "YouTube URL")).strip()
        video_id = config_clients.youtube_video_id(video_url)
        if not video_id:
            print(f"Row {row_number} ('{row_title}') is Approved but has no valid YouTube URL; skipping.")
            continue

        live_info = youtube_ops.get_youtube_video_details(video_id)
        if live_info is None:
            print(f"WARNING: Row {row_number} ('{row_title}') references video {video_id}, which was not found on YouTube.")
            config_clients.sheets_call_with_retry(
                config_clients.sheet.update_cell,
                row_number,
                sheets_drive.STATUS_COL,
                "Missing on YouTube",
            )
            continue

        print(
            f"Matched Row {row_number} ('{row_title}') -> YouTube Video {video_id} "
            f"('{live_info['yt_title']}'), current privacyStatus='{live_info['privacy_status']}'."
        )

        existing_sched = str(sheets_drive.value_from_row(row, "Scheduled Date")).strip()
        existing_social_post = str(sheets_drive.value_from_row(row, "Social Post")).strip()
        existing_comment_status = str(sheets_drive.value_from_row(row, "Comment Status")).strip()
        existing_playlist_status = str(sheets_drive.value_from_row(row, "Playlist Status")).strip()
        canonical_yt_url = video_url or f"https://www.youtube.com/watch?v={video_id}"

        if live_info["privacy_status"] == "public":
            published_sast = config_clients.format_iso_to_sast(
                live_info["published_at"],
                fallback_iso=existing_sched or datetime.now(config_clients.SAST_TZ).isoformat(timespec="seconds"),
            )
            print(
                f"Row {row_number} ('{row_title}', video {video_id}) is already Public on YouTube "
                f"(publishedAt={published_sast}). Syncing sheet to 'Published'."
            )
        else:
            print(f"Publishing approved row {row_number} ('{row_title}'), video {video_id}, immediately as Public.")
            youtube_ops.publish_video_public(video_id)
            published_sast = datetime.now(config_clients.SAST_TZ).isoformat(timespec="seconds")

        batch_updates = [
            {"range": gspread.utils.rowcol_to_a1(row_number, sheets_drive.SCHEDULE_COL), "values": [[published_sast]]},
            {"range": gspread.utils.rowcol_to_a1(row_number, sheets_drive.STATUS_COL), "values": [["Published"]]},
        ]

        if existing_social_post and not existing_comment_status.casefold().startswith("posted"):
            s2_parent_url = (
                config_clients.extract_first_youtube_url(
                    sheets_drive.value_from_row(row, "Details"),
                    sheets_drive.value_from_row(row, "Creative Brief"),
                )
                if row_is_short
                else ""
            )
            s2_rel_title, s2_rel_url = (
                ("", "")
                if row_is_short
                else youtube_ops.find_related_devotional_for_continue_study(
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
            s2_comment = youtube_ops.format_question_first_comment(
                existing_social_post,
                fallback_study_title=row_title,
                continue_study_block=s2_continue_line,
            )
            s2_reply_seed = youtube_ops.build_reply_seed_text(
                study_title=row_title,
                study_scripture=row_scripture,
                is_short=row_is_short,
                parent_study_url=s2_parent_url,
                related_dev_title=s2_rel_title,
                related_dev_url=s2_rel_url,
            )
            comment_result = youtube_ops.post_youtube_comment(video_id, s2_comment, reply_seed_text=s2_reply_seed)
            batch_updates.append(
                {"range": gspread.utils.rowcol_to_a1(row_number, sheets_drive.COMMENT_STATUS_COL), "values": [[comment_result]]}
            )

        if row_category:
            row["Video Status"] = "Published"
            if not existing_playlist_status.casefold().startswith("added:"):
                playlist_result = youtube_ops.assign_video_to_category_playlist(video_id, row_category)
                batch_updates.append(
                    {"range": gspread.utils.rowcol_to_a1(row_number, sheets_drive.PLAYLIST_STATUS_COL), "values": [[playlist_result]]}
                )
            else:
                pl_id, pl_title, _ = youtube_ops.resolve_playlist_for_category(row_category, auto_create=False)
                if pl_id:
                    youtube_ops.ensure_playlist_details(pl_id, pl_title, row_category)

        config_clients.sheets_call_with_retry(config_clients.sheet.batch_update, batch_updates)
        print(f"Row {row_number} ('{row_title}') is now Public on YouTube and marked 'Published' ({published_sast}).")

        try:
            content_prompts.create_shorts_spinoff_micro_seed(
                parent_row_number=row_number,
                parent_row=row,
                parent_youtube_url=canonical_yt_url,
                parent_scheduled_iso=published_sast,
            )
        except Exception as spinoff_err:
            print(f"WARNING: Row {row_number} published, but Micro-Seed Shorts spinoff failed: {spinoff_err}")

        return True

    return False


def render_and_stage_row(target_row, study):
    """Render a Ready row (Short, Devotional, or Teaching), upload Unlisted, sync metadata, and notify."""
    study_title = str(sheets_drive.value_from_row(study, "Title", default="Untitled Study")).strip()
    study_category = str(sheets_drive.value_from_row(study, "Category")).strip()
    study_scripture = str(sheets_drive.value_from_row(study, "Scripture")).strip()
    study_summary = str(sheets_drive.value_from_row(study, "Summary")).strip()
    study_details = str(sheets_drive.value_from_row(study, "Details")).strip()
    study_scheduled_sast = str(sheets_drive.value_from_row(study, "Scheduled Date")).strip()

    raw_format = str(sheets_drive.value_from_row(study, "Video Format", default="Devotional")).strip()
    format_key = config_clients.resolve_format_key(raw_format)
    fmt_cfg = config_clients.FORMAT_CONFIG[format_key]
    video_format = fmt_cfg["label"]
    is_short = (format_key == "short")
    is_teaching = (format_key == "teaching")

    creative_brief = str(sheets_drive.value_from_row(study, "Creative Brief")).strip()
    slide_breakdown = str(sheets_drive.value_from_row(study, "Slide Breakdown")).strip()
    visual_theme = str(sheets_drive.value_from_row(study, "Visual Theme", default="navy_gold")).strip().lower()
    voice_choice = str(sheets_drive.value_from_row(study, "Voice Style")).strip()
    music_ref = str(sheets_drive.value_from_row(study, "Music Track")).strip()
    background_ref = str(sheets_drive.value_from_row(study, "Background Image")).strip()
    mix_level_raw = str(sheets_drive.value_from_row(study, "Mix Level")).strip() or fmt_cfg["default_mix"]

    speech_rate_col = str(sheets_drive.value_from_row(study, "Speech Rate")).strip()
    rate_match = re.search(r"\[Speech Rate:\s*([+-]?\d+%)\s*\]", creative_brief, flags=re.IGNORECASE)
    speech_rate = media_engine.normalize_edge_tts_rate(
        speech_rate_col or (rate_match.group(1) if rate_match else fmt_cfg["default_speech_rate"]),
        default=fmt_cfg["default_speech_rate"],
    )
    clean_creative_brief = re.sub(
        r"\s*\[Speech Rate:\s*[+-]?\d+%\s*\]", "", creative_brief, flags=re.IGNORECASE
    ).strip()

    print(
        f"Rendering row {target_row}: {study_title} ({video_format} | "
        f"Category: {study_category or 'General'} | Mix Level: {mix_level_raw} | "
        f"Speech Rate: {speech_rate} | Backgrounds: {fmt_cfg['bg_count']})."
    )

    bg_paths, used_bg_ids = sheets_drive.download_multiple_drive_assets(
        background_ref,
        f"drive_background_r{target_row}",
        count=fmt_cfg["bg_count"],
        fallback_folder_name=config_clients.BG_FOLDER_NAME,
        state_key="LAST_BG_INDEX",
        asset_kind="image",
    )
    local_background = bg_paths[0] if bg_paths else ""
    used_bg_file_id = used_bg_ids[0] if used_bg_ids else ""

    local_music, used_music_file_id = sheets_drive.download_drive_asset(
        music_ref,
        f"drive_music_r{target_row}",
        fallback_folder_name=config_clients.MUSIC_FOLDER_NAME,
        state_key="LAST_MUSIC_INDEX",
        asset_kind="audio",
    )

    parent_study_url = (
        config_clients.extract_first_youtube_url(study_details, creative_brief) if is_short else ""
    )
    parent_study_title = youtube_ops.find_parent_study_title(parent_study_url) if parent_study_url else ""

    related_dev_title, related_dev_url = (
        ("", "")
        if is_short
        else youtube_ops.find_related_devotional_for_continue_study(
            current_row_number=target_row,
            category_name=study_category,
        )
    )

    if is_teaching:
        pkg = content_prompts.generate_teaching_script_package(
            study_title=study_title,
            study_category=study_category,
            study_scripture=study_scripture,
            study_summary=study_summary,
            study_details=study_details,
            clean_creative_brief=clean_creative_brief,
            slide_breakdown=slide_breakdown,
            related_dev_title=related_dev_title,
        )
    else:
        pkg = content_prompts.generate_study_script_package(
            study_title=study_title,
            study_category=study_category,
            study_scripture=study_scripture,
            study_summary=study_summary,
            study_details=study_details,
            video_format=video_format,
            is_short=is_short,
            clean_creative_brief=clean_creative_brief,
            slide_breakdown=slide_breakdown,
            parent_study_url=parent_study_url,
            related_dev_title=related_dev_title,
        )

    youtube_title = pkg["youtube_title"]
    alt_youtube_title = pkg["alt_youtube_title"]
    youtube_description = pkg["youtube_description"]
    card_subtitle = pkg["card_subtitle"]
    thumbnail_hook = pkg["thumbnail_hook"]
    alt_thumbnail_hook = pkg["alt_thumbnail_hook"]
    social_post_body = pkg["social_post_body"]
    slides_data = pkg["slides_data"]
    narration = pkg["narration"]

    selected_voice = voice_choice or "en-PH-JamesNeural"
    print(f"Selected Voice Style -> voice='{selected_voice}', rate='{speech_rate}'")

    theme_colors = config_clients.PALETTES.get(visual_theme, config_clients.PALETTES["navy_gold"])
    thumbnail_path = f"youtube_thumbnail_r{target_row}.jpg"
    alt_thumbnail_path = f"youtube_thumbnail_alt_r{target_row}.jpg"
    media_engine.make_youtube_thumbnail(
        output_path=thumbnail_path,
        hook_text=thumbnail_hook,
        scripture_text=study_scripture,
        background_path=local_background,
        theme_name=visual_theme,
    )
    media_engine.make_youtube_thumbnail(
        output_path=alt_thumbnail_path,
        hook_text=alt_thumbnail_hook,
        scripture_text=study_scripture,
        background_path=local_background,
        theme_name=visual_theme,
    )

    video_path = f"bible_study_video_r{target_row}.mp4"
    if is_teaching:
        _, slide_durations, crossfade_sec = media_engine.render_teaching_video_memory_safe(
            target_row=target_row,
            video_path=video_path,
            slides_data=slides_data,
            selected_voice=selected_voice,
            speech_rate=speech_rate,
            local_music=local_music,
            background_paths=bg_paths,
            mix_level_raw=mix_level_raw,
            study_title=study_title,
            study_scripture=study_scripture,
            card_subtitle=card_subtitle,
            theme_colors=theme_colors,
            duck_ratio=fmt_cfg["duck_ratio"],
        )
    else:
        voice_path = f"voiceover_r{target_row}.mp3"
        word_timings, cleaned_narration_text = asyncio.run(
            media_engine.synthesize_voiceover(
                narration,
                voice_path,
                voice_name=selected_voice,
                speech_rate=speech_rate,
            )
        )
        _, slide_durations, crossfade_sec = media_engine.render_video_file(
            target_row=target_row,
            video_path=video_path,
            voice_path=voice_path,
            local_music=local_music,
            local_background=local_background,
            mix_level_raw=mix_level_raw,
            slides_data=slides_data,
            word_timings=word_timings,
            cleaned_narration_text=cleaned_narration_text,
            study_title=study_title,
            study_scripture=study_scripture,
            card_subtitle=card_subtitle,
            theme_colors=theme_colors,
            is_short=is_short,
            duck_ratio=fmt_cfg["duck_ratio"],
        )

    continue_study_line = ""
    if related_dev_url:
        cat_badge = f" ({study_category})" if study_category else ""
        continue_study_line = f"📖 Continue the Study{cat_badge}: {related_dev_title}\n{related_dev_url}"
        if related_dev_url not in youtube_description:
            youtube_description = f"{youtube_description}\n\n{continue_study_line}"
        print(f"Linked 'Continue the Study' bridge -> '{related_dev_title}' ({related_dev_url}).")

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

    study_context_blob = f"{study_title} {study_summary} {study_details} {study_category}"
    final_tags = sheets_drive.select_tags_from_library(
        raw_selected_tags=pkg["raw_youtube_tags"],
        study_text=study_context_blob,
        max_tags=14,
        max_total_chars=460,
    )
    print(f"Selected {len(final_tags)} TagLibrary tags: {final_tags}")

    video_id = youtube_ops.upload_video_and_thumbnail(
        video_path=video_path,
        thumbnail_path=thumbnail_path,
        youtube_title=youtube_title,
        youtube_description=youtube_description,
        final_tags=final_tags,
        is_short=is_short,
        category_id=fmt_cfg["category_id"],
    )

    youtube_url = f"https://www.youtube.com/watch?v={video_id}"
    study["YouTube URL"] = youtube_url
    study["Video Status"] = "Pending Review"

    playlist_status = youtube_ops.assign_video_to_category_playlist(video_id, study_category)
    extra_playlist = fmt_cfg.get("extra_playlist", "").strip()
    if extra_playlist and extra_playlist.casefold() != study_category.casefold():
        extra_pl_status = youtube_ops.assign_video_to_category_playlist(video_id, extra_playlist)
        if extra_pl_status.casefold().startswith("added:"):
            playlist_status = f"{playlist_status} + {extra_playlist}"

    if is_short and parent_study_url and parent_study_url != youtube_url:
        final_social_post = (
            social_post_body
            if parent_study_url in social_post_body
            else f"{social_post_body}\n\nWatch the full study: {parent_study_url}"
        )
        comment_body = youtube_ops.format_question_first_comment(
            final_social_post,
            fallback_study_title=study_title,
        )
    elif is_short:
        final_social_post = (
            social_post_body
            if youtube_url in social_post_body
            else f"{social_post_body}\n\nWatch this Short: {youtube_url}"
        )
        comment_body = youtube_ops.format_question_first_comment(
            social_post_body,
            fallback_study_title=study_title,
        )
    else:
        final_social_post = (
            social_post_body
            if youtube_url in social_post_body
            else f"{social_post_body}\n\nWatch the full study: {youtube_url}"
        )
        comment_body = youtube_ops.format_question_first_comment(
            social_post_body,
            fallback_study_title=study_title,
            continue_study_block=continue_study_line,
        )

    reply_seed_body = youtube_ops.build_reply_seed_text(
        study_title=study_title,
        study_scripture=study_scripture,
        is_short=is_short,
        parent_study_url=parent_study_url,
        related_dev_title=related_dev_title,
        related_dev_url=related_dev_url,
    )
    comment_status = youtube_ops.post_youtube_comment(video_id, comment_body, reply_seed_text=reply_seed_body)

    sheet_updates = [
        {"range": gspread.utils.rowcol_to_a1(target_row, sheets_drive.YOUTUBE_URL_COL), "values": [[youtube_url]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, sheets_drive.STATUS_COL), "values": [["Pending Review"]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, sheets_drive.SOCIAL_POST_COL), "values": [[final_social_post]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, sheets_drive.COMMENT_STATUS_COL), "values": [[comment_status]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, sheets_drive.PLAYLIST_STATUS_COL), "values": [[playlist_status]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, sheets_drive.ALT_TITLE_COL), "values": [[alt_youtube_title]]},
        {"range": gspread.utils.rowcol_to_a1(target_row, sheets_drive.ALT_HOOK_COL), "values": [[alt_thumbnail_hook]]},
    ]
    if used_music_file_id:
        sheet_updates.append(
            {"range": gspread.utils.rowcol_to_a1(target_row, sheets_drive.MUSIC_TRACK_COL), "values": [[used_music_file_id]]}
        )
    if used_bg_file_id:
        sheet_updates.append(
            {"range": gspread.utils.rowcol_to_a1(target_row, sheets_drive.BG_IMAGE_COL), "values": [[used_bg_file_id]]}
        )

    config_clients.sheets_call_with_retry(config_clients.sheet.batch_update, sheet_updates)

    study["Social Post"] = final_social_post
    study["Comment Status"] = comment_status
    study["Playlist Status"] = playlist_status
    study["Alt Title"] = alt_youtube_title
    study["Alt Thumbnail Hook"] = alt_thumbnail_hook
    if used_music_file_id:
        study["Music Track"] = used_music_file_id
    if used_bg_file_id:
        study["Background Image"] = used_bg_file_id

    print(f"Uploaded {video_format} video as Unlisted (Pending Review): {youtube_url}")
    print(f"Row {target_row} updated -> Comment: '{comment_status}' | Playlist: '{playlist_status}'.")

    try:
        youtube_ops.send_review_notification(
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
    return youtube_url, format_key


def main():
    sheets_drive.init_sheet_state()

    if config_clients.DISPATCH_ACTION == "send_approval_notifications":
        run_approval_notifications()
        return

    if run_stage2_publish_approved():
        return

    ready_rows = []
    for row_number, row in enumerate(sheets_drive.records, start=2):
        if str(sheets_drive.value_from_row(row, "Video Status")).strip().casefold() == "ready":
            schedule_text = str(sheets_drive.value_from_row(row, "Scheduled Date")).strip()
            ready_rows.append((schedule_text or "9999-12-31T23:59:59+02:00", row_number, row))

    if not ready_rows:
        print("No rows marked Ready or Approved. Nothing to do.")
        return

    ready_rows.sort(key=lambda item: item[0])
    _, target_row, study = ready_rows[0]

    parent_youtube_url, rendered_format_key = render_and_stage_row(target_row, study)

    if config_clients.FORMAT_CONFIG[rendered_format_key]["spinoff_shorts"] > 0:
        try:
            parent_sched = str(sheets_drive.value_from_row(study, "Scheduled Date")).strip()
            child_shorts = content_prompts.create_shorts_spinoff_micro_seed(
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
                f"WARNING: {rendered_format_key.title()} Row {target_row} succeeded, but immediate Micro-Seed Shorts "
                f"generation/render encountered an error: {child_exc}"
            )


if __name__ == "__main__":
    main()
