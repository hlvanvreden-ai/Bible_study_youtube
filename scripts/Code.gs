const SAST_TIMEZONE = "Africa/Johannesburg";
const REPO_OWNER = "hlvanvreden-ai";
const REPO_NAME = "Bible_study_youtube";

function formatSAST(dateObj) {
  return Utilities.formatDate(dateObj, SAST_TIMEZONE, "yyyy-MM-dd'T'HH:mm:ss'+02:00'");
}

function safeNotify(message) {
  Logger.log(message);
  try {
    SpreadsheetApp.getUi().alert(message);
  } catch (e) {
    // Running from Apps Script editor or time-driven trigger where UI is unavailable
  }
}

/**
 * Custom Spreadsheet Menu — includes every stage of the pipeline in order.
 */
function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu("🎬 Video Pipeline")
    .addItem("🚀 Run Full Pipeline in One Go", "runFullPipelineOneGo")
    .addSeparator()
    .addItem("1. Fetch New Studies from NotebookLM", "manualFetchFromNotebook")
    .addItem("1b. Sync Studies from Google Drive Inbox", "manualSyncDriveStudies")
    .addItem("2. Prepare Render Metadata (Creative Brief & Slides)", "manualPrepareMetadata")
    .addItem("3. Render Next Video (Unlisted)", "manualRunCompletePipeline")
    .addItem("4. Send Approval Emails (Review → Pending Review)", "manualSendApprovalEmails")
    .addItem("5. Schedule Approved Videos on YouTube", "manualScheduleApprovedVideos")
    .addSeparator()
    .addItem("Fill Missing Ready Dates & Templates (SAST)", "fillMissingReadyDates")
    .addItem("Setup / Populate 'CreativeBriefs' Tab", "setupCreativeBriefsSheet")
    .addItem("Reset Creative Brief Rotation to Row 2", "resetBriefCounter")
    .addItem("Reset Template Rotation to Row 2", "resetTemplateCounter")
    .addItem("Reset Background & Music Rotation Only", "resetMediaCounters")
    .addSeparator()
    .addItem("⚙️ Enable Automated Trigger (Every 6h)", "setupAutomaticTriggers")
    .addItem("🛑 Disable Automated Triggers", "removeAutomaticTriggers")
    .addToUi();
}

/**
 * Rebalances all 'Ready' rows so each study gets its own unique day (1 per day):
 * - Any newly fetched rows (row > priorityFromRow) get TODAY (+30 mins SAST) first.
 * - Remaining 'Ready' rows are spaced 1 per day (+1 day, +2 days, ...) at 06:00:00+02:00.
 * - Skips any calendar days already claimed by Approved / Pending Review / Scheduled rows.
 */
function assignOnePerDayDates(sheet, priorityFromRow) {
  const lastRow = sheet.getLastRow();
  if (lastRow < 2) return;

  const now = new Date();
  const todayStr = Utilities.formatDate(now, SAST_TIMEZONE, "yyyy-MM-dd");

  const usedDays = new Set();
  const readyRows = [];

  for (let r = 2; r <= lastRow; r++) {
    const titleVal = String(sheet.getRange(r, 2).getValue() || "").trim();
    if (!titleVal) continue;

    const status = String(sheet.getRange(r, 7).getValue() || "").trim().toLowerCase();
    const rawDate = sheet.getRange(r, 8).getValue();
    const dateStr = rawDate instanceof Date ? formatSAST(rawDate) : String(rawDate || "").trim();

    if (status === "approved" || status === "pending review" || status === "scheduled") {
      if (dateStr.length >= 10) usedDays.add(dateStr.substring(0, 10));
    } else if (status === "ready") {
      readyRows.push({
        row: r,
        isNewToday: Boolean(priorityFromRow && r > priorityFromRow),
        currentDate: dateStr,
      });
    }
  }

  if (readyRows.length === 0) return;

  // Prioritize newly fetched rows today first, then order remaining Ready rows from top to bottom
  readyRows.sort((a, b) => {
    if (a.isNewToday !== b.isNewToday) return a.isNewToday ? -1 : 1;
    return a.row - b.row;
  });

  let dayOffset = 0;

  for (let i = 0; i < readyRows.length; i++) {
    const item = readyRows[i];

    let candidateDateObj;
    let candidateDayStr;
    while (true) {
      candidateDateObj = new Date(now.getTime() + dayOffset * 24 * 60 * 60 * 1000);
      candidateDayStr = Utilities.formatDate(candidateDateObj, SAST_TIMEZONE, "yyyy-MM-dd");
      dayOffset++;
      if (!usedDays.has(candidateDayStr)) {
        usedDays.add(candidateDayStr);
        break;
      }
    }

    let assignedTimestamp;
    if (candidateDayStr === todayStr) {
      assignedTimestamp = formatSAST(new Date(now.getTime() + 30 * 60 * 1000));
    } else {
      assignedTimestamp = `${candidateDayStr}T06:00:00+02:00`;
    }

    sheet.getRange(item.row, 8).setValue(assignedTimestamp);
  }
}

/**
 * Runs the entire end-to-end pipeline in sequence:
 * 1. Syncs Google Drive Inbox & fetches new studies from NotebookLM via GitHub Actions
 * 2. Promotes unstarted rows to Ready, rotates Creative Briefs & Templates, & spaces 1 per day
 * 3. Triggers metadata enrichment & Stage 1 video rendering + Review Email
 */
function runFullPipelineOneGo() {
  const sheet = SpreadsheetApp.getActiveSpreadsheet().getSheetByName("Sheet1");
  if (!sheet) {
    throw new Error("Sheet1 not found in active spreadsheet.");
  }
  const initialLastRow = sheet.getLastRow();

  syncStudiesFromDriveInbox(true);

  // Step 1: Trigger NotebookLM sync on GitHub Actions
  dispatchGitHubEvent("fetch_notebook_studies", true);

  // Wait up to 90 seconds for GitHub Actions to spin up and append new studies (polling every 5s)
  for (let attempt = 0; attempt < 18; attempt++) {
    Utilities.sleep(5000);
    SpreadsheetApp.flush();
    if (sheet.getLastRow() > initialLastRow) {
      // Give multi-row batch appends 3 extra seconds to finish writing all rows
      Utilities.sleep(3000);
      SpreadsheetApp.flush();
      break;
    }
  }

  // Step 2: Prepare all blank/Not Started rows with Creative Briefs + Templates (Voice & Theme rotation)
  const lastRow = sheet.getLastRow();
  let preparedCount = 0;
  let lastMedia = null;

  for (let r = 2; r <= lastRow; r++) {
    const titleVal = String(sheet.getRange(r, 2).getValue() || "").trim();
    if (!titleVal) continue;

    const statusCell = sheet.getRange(r, 7);
    const briefCell = sheet.getRange(r, 11);
    const themeCell = sheet.getRange(r, 13);
    const voiceCell = sheet.getRange(r, 14);
    const status = String(statusCell.getValue() || "").trim();

    if (status === "" || status === "Not Started") {
      statusCell.setValue("Ready");
    }

    if (
      String(statusCell.getValue()).trim() === "Ready" &&
      (
        !String(briefCell.getValue() || "").trim() ||
        !String(themeCell.getValue() || "").trim() ||
        !String(voiceCell.getValue() || "").trim()
      )
    ) {
      lastMedia = applyTemplateAndDriveMedia(sheet, r);
      preparedCount++;
    }
  }

  // Step 2b: Space all Ready rows 1-per-day, giving any newly fetched study today's priority slot
  assignOnePerDayDates(sheet, initialLastRow);

  // Step 2c: Trigger Python preparation metadata script workflow
  dispatchGitHubEvent("prepare_study_metadata", true);

  // Pause 3 seconds so GitHub registers prepare_study_metadata in the concurrency queue first
  Utilities.sleep(3000);

  // Step 3: Trigger Stage 1 Video Render & Review Email
  dispatchGitHubEvent("build_daily_video", true);

  const mediaInfo = lastMedia
    ? `\nBackground: ${lastMedia.bgFileName || "Preset"} (${lastMedia.bgCount || 0} in Drive)\n` +
      `Soundtrack: ${lastMedia.musicFileName || "Preset"} (${lastMedia.musicCount || 0} in Drive)`
    : "";

  safeNotify(
    `🚀 Full Pipeline Triggered!\n` +
      `Rows prepared: ${preparedCount}\n` +
      `Scheduled 1 study per day (today's new study prioritized).\n` +
      `GitHub Actions is running metadata preparation and rendering your video shortly.${mediaInfo}`
  );
}

/**
 * Cycles deterministically through BG_FOLDER_ID and MUSIC_FOLDER_ID in Google Drive
 * using persistent Script Properties counters (LAST_BG_INDEX, LAST_MUSIC_INDEX).
 */
function getNextRotatedDriveMedia() {
  const props = PropertiesService.getScriptProperties();
  const bgFolderId = String(props.getProperty("BG_FOLDER_ID") || "").trim();
  const musicFolderId = String(props.getProperty("MUSIC_FOLDER_ID") || "").trim();

  const pickNextFromFolder = (folderId, counterKey, mimePrefix, validExts) => {
    if (!folderId) return { id: "", name: "", count: 0 };
    const folder = DriveApp.getFolderById(folderId);
    const iter = folder.getFiles();
    const items = [];

    while (iter.hasNext()) {
      const file = iter.next();
      if (file.isTrashed()) continue;
      const name = file.getName();
      const lower = name.toLowerCase();
      const mime = file.getMimeType() || "";
      const matchesMime = mime.indexOf(mimePrefix) === 0;
      const matchesExt = validExts.some((ext) => lower.endsWith(ext));
      if (matchesMime || matchesExt) {
        items.push({ id: file.getId(), name: name });
      }
    }

    if (items.length === 0) return { id: "", name: "", count: 0 };
    items.sort((a, b) => a.name.localeCompare(b.name));

    const lastIdx = parseInt(props.getProperty(counterKey) || "-1", 10);
    const nextIdx = (lastIdx + 1) % items.length;
    props.setProperty(counterKey, String(nextIdx));

    return { id: items[nextIdx].id, name: items[nextIdx].name, count: items.length };
  };

  const nextBg = pickNextFromFolder(
    bgFolderId,
    "LAST_BG_INDEX",
    "image/",
    [".jpg", ".jpeg", ".png", ".webp"]
  );
  const nextMusic = pickNextFromFolder(
    musicFolderId,
    "LAST_MUSIC_INDEX",
    "audio/",
    [".mp3", ".wav", ".m4a", ".aac", ".ogg"]
  );

  return {
    bgFileId: nextBg.id,
    bgFileName: nextBg.name,
    bgCount: nextBg.count,
    musicFileId: nextMusic.id,
    musicFileName: nextMusic.name,
    musicCount: nextMusic.count,
  };
}

/**
 * Creates and populates the 'CreativeBriefs' tab with 7 distinct presentation styles
 * if the sheet does not exist yet or currently has no preset rows.
 */
function setupCreativeBriefsSheet() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let briefSheet = ss.getSheetByName("CreativeBriefs");

  if (!briefSheet) {
    briefSheet = ss.insertSheet("CreativeBriefs");
  }

  if (briefSheet.getLastRow() >= 2) {
    safeNotify(
      "The 'CreativeBriefs' tab already contains presentation styles (Row 2+). " +
        "No existing rows were overwritten."
    );
    return;
  }

  const rows = [
    [
      "Style Name",
      "Creative Brief (Copied to Sheet1 Col K)",
      "Slide Breakdown (Copied to Sheet1 Col L)",
      "Speech Rate",
    ],
    [
      "1. The Myth-Buster",
      "Style: Contrast & Reframe. Open by naming a common misconception or worldly reflex viewers believe. Dismantle it sharply using the anchor Scripture, contrast the old mindset vs. the Kingdom mindset, and end with one bold truth to remember. Direct, punchy sentences.",
      "Slide 1: The Common Trap | Slide 2: What Scripture Actually Says | Slide 3: The Mindset Shift | Slide 4: One Truth to Hold",
      "0%",
    ],
    [
      "2. Deep Word Study",
      "Style: Scholarly Unpacking. Center the entire video on 1-2 key Hebrew or Greek words (or pivotal phrases) in the study. Break down their root meaning, show how that nuance transforms the anchor verse, and apply it practically. Clear, curious, insightful tone.",
      "Slide 1: One Word Changes Everything | Slide 2: The Original Meaning | Slide 3: The Verse Re-Read | Slide 4: Living It Today",
      "-3%",
    ],
    [
      "3. Guided Meditation",
      "Style: Slow Contemplative Prayer. Speak in an intimate, unhurried cadence using second-person ('you') and first-person ('we'). Weave short Scripture phrases with reflective pauses, turning the study into a guided 3-minute sanctuary moment rather than a lecture.",
      "Slide 1: Be Still | Slide 2: Hearing the Word | Slide 3: Resting in the Promise | Slide 4: Spoken Prayer",
      "-8%",
    ],
    [
      "4. The Storyteller",
      "Style: Narrative Immersion. Open by placing the viewer inside the human moment behind the Scripture (the pressure, silence, or tension the biblical writer felt). Draw a vivid bridge from their historical reality to the viewer's week today.",
      "Slide 1: The Scene | Slide 2: The Turning Point | Slide 3: The Eternal Principle | Slide 4: Your Moment Today",
      "-4%",
    ],
    [
      "5. The 3-Step Playbook",
      "Style: Practical Action Guide. Treat the study as a clear, numbered spiritual strategy. Open with the exact daily struggle, then walk through 3 concrete, actionable steps drawn strictly from the study notes. Crisp, structured, and memorable.",
      "Slide 1: The Daily Battle | Slide 2: Step 1 | Slide 3: Step 2 | Slide 4: Step 3 & Prayer",
      "-1%",
    ],
    [
      "6. Socratic Reflection",
      "Style: Question-Led Inquiry. Open with two piercing, relatable questions that make the viewer pause. Use the Scripture to answer those questions gently but honestly, and close by leaving the viewer with one single self-examination question to carry into their day.",
      "Slide 1: A Question for Today | Slide 2: The Honest Answer | Slide 3: Scripture's Perspective | Slide 4: Carry This Question",
      "-5%",
    ],
    [
      "7. Covenant Declaration",
      "Style: Bold Identity & Faith. Deliver the study as an encouraging, faith-building reminder of who the believer is in Christ. Use rhythmic, declarative phrasing grounded in the study's verses, building toward a strong closing declaration.",
      "Slide 1: Who You Are | Slide 2: The Covenant Anchor | Slide 3: Standing Firm | Slide 4: Today's Declaration",
      "0%",
    ],
  ];

  briefSheet.getRange(1, 1, rows.length, 4).setValues(rows);
  briefSheet.getRange(1, 1, 1, 4).setFontWeight("bold");
  briefSheet.setFrozenRows(1);
  briefSheet.autoResizeColumns(1, 4);

  PropertiesService.getScriptProperties().setProperty("LAST_BRIEF_ROW", "1");
  safeNotify("Created and populated 'CreativeBriefs' with 7 presentation styles!");
}

/**
 * Cycles independently through the 'CreativeBriefs' tab (Row 2 -> last row -> Row 2)
 * using Script Property 'LAST_BRIEF_ROW'.
 * Populates Sheet1 Column K (Creative Brief) and Column L (Slide Breakdown)
 * ONLY if Column K is currently blank, preserving manual overrides.
 */
function applyNextCreativeBrief(sheet, targetRow) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const briefSheet = ss.getSheetByName("CreativeBriefs");
  if (!briefSheet || briefSheet.getLastRow() < 2) return null;

  const briefCell = sheet.getRange(targetRow, 11);      // Col K: Creative Brief
  const breakdownCell = sheet.getRange(targetRow, 12);  // Col L: Slide Breakdown

  // If Col K already has a brief (e.g., manual override or previously assigned), do not overwrite
  // or attach an unrelated rotated Slide Breakdown to it.
  if (String(briefCell.getValue() || "").trim() !== "") return null;

  const lastRow = briefSheet.getLastRow();
  const allRows = briefSheet.getRange(2, 1, lastRow - 1, 4).getValues();
  const validBriefs = [];

  for (let i = 0; i < allRows.length; i++) {
    const r = allRows[i];
    const styleName = String(r[0] || "").trim();
    const briefText = String(r[1] || "").trim();
    const breakdownText = String(r[2] || "").trim();
    const speechRate = String(r[3] || "").trim();

    if (briefText || breakdownText) {
      validBriefs.push({
        rowNum: i + 2,
        styleName: styleName,
        brief: briefText,
        breakdown: breakdownText,
        speechRate: speechRate,
      });
    }
  }

  if (validBriefs.length === 0) return null;

  const props = PropertiesService.getScriptProperties();
  const lastUsedRow = parseInt(props.getProperty("LAST_BRIEF_ROW") || "1", 10);
  const chosen = validBriefs.find((item) => item.rowNum > lastUsedRow) || validBriefs[0];

  if (chosen.brief) {
    let finalBrief = chosen.brief;
    // Embed optional Speech Rate tag (e.g., [Speech Rate: -8%]) for Python's edge-tts rate
    if (chosen.speechRate && !/\[Speech Rate:/i.test(finalBrief)) {
      finalBrief = `${finalBrief} [Speech Rate: ${chosen.speechRate}]`;
    }
    briefCell.setValue(finalBrief);
  }

  if (!String(breakdownCell.getValue() || "").trim() && chosen.breakdown) {
    breakdownCell.setValue(chosen.breakdown);
  }

  props.setProperty("LAST_BRIEF_ROW", String(chosen.rowNum));
  return chosen;
}

/**
 * 1. Independently cycles Presentation Style (Col K & Col L) from 'CreativeBriefs'.
 * 2. Independently cycles Visual Theme (Col M) & Voice Style (Col N) from 'Templates'
 *    (falling back to Templates Col K only if CreativeBriefs did not populate it).
 * 3. Leaves Col O and Col P blank so Python rotates fresh Drive assets via _PipelineState.
 */
function applyTemplateAndDriveMedia(sheet, targetRow) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const tplSheet = ss.getSheetByName("Templates");
  const props = PropertiesService.getScriptProperties();

  // 1. Independently cycle Presentation Style from 'CreativeBriefs'
  applyNextCreativeBrief(sheet, targetRow);

  const briefCell = sheet.getRange(targetRow, 11);  // Col K: Creative Brief
  const themeCell = sheet.getRange(targetRow, 13);  // Col M: Visual Theme
  const voiceCell = sheet.getRange(targetRow, 14);  // Col N: Voice Style

  const needsTemplate =
    !String(briefCell.getValue() || "").trim() ||
    !String(themeCell.getValue() || "").trim() ||
    !String(voiceCell.getValue() || "").trim();

  // 2. Independently cycle Visual Theme & Voice Style from 'Templates' only if needed
  if (needsTemplate && tplSheet && tplSheet.getLastRow() >= 2) {
    const lastRow = tplSheet.getLastRow();
    const allRows = tplSheet.getRange(2, 1, lastRow - 1, 16).getValues();
    const validRows = [];

    for (let i = 0; i < allRows.length; i++) {
      const r = allRows[i];
      const voiceCandidate = String(r[13] || r[3] || "").trim();
      const briefCandidate = String(r[10] || r[1] || "").trim();
      const themeCandidate = String(r[12] || r[2] || "").trim();
      if (voiceCandidate || briefCandidate || themeCandidate) {
        validRows.push({
          rowNum: i + 2,
          brief: briefCandidate,
          theme: themeCandidate,
          voice: voiceCandidate,
        });
      }
    }

    if (validRows.length > 0) {
      let lastUsedRow = parseInt(props.getProperty("LAST_TEMPLATE_ROW") || "1", 10);
      let chosen = validRows.find((item) => item.rowNum > lastUsedRow) || validRows[0];

      // Only falls back to Templates Col K if CreativeBriefs did not populate it
      if (!String(briefCell.getValue() || "").trim() && chosen.brief) {
        briefCell.setValue(chosen.brief);
      }
      if (!String(themeCell.getValue() || "").trim() && chosen.theme) {
        themeCell.setValue(chosen.theme);
      }
      if (!String(voiceCell.getValue() || "").trim() && chosen.voice) {
        voiceCell.setValue(chosen.voice);
      }

      props.setProperty("LAST_TEMPLATE_ROW", String(chosen.rowNum));
    }
  }

  if (!String(themeCell.getValue() || "").trim()) themeCell.setValue("navy_gold");
  if (!String(voiceCell.getValue() || "").trim()) voiceCell.setValue("en-PH-JamesNeural");

  // Leave Col O (Music Track) and Col P (Background Image) blank so Python rotates
  // dynamically at render time using _PipelineState (LAST_BG_INDEX & LAST_MUSIC_INDEX).
  return null;
}

/**
 * Menu Step 1: Fetch new studies from NotebookLM.
 */
function manualFetchFromNotebook() {
  dispatchGitHubEvent("fetch_notebook_studies", false);
}

/**
 * Menu Step 2: Populate Creative Brief, Slide Breakdown, Visual Theme.
 */
function manualPrepareMetadata() {
  dispatchGitHubEvent("prepare_study_metadata", false);
}

/**
 * Menu Step 3: Trigger Video Render Only (renders the next Ready video as Unlisted).
 */
function manualRunCompletePipeline() {
  dispatchGitHubEvent("build_daily_video", false);
}

/**
 * Menu Step 4: Trigger approval_manager.py (`notify`) to email links for any rows in 'Review'
 * and advance them to 'Pending Review'.
 */
function manualSendApprovalEmails() {
  const sheet = SpreadsheetApp.getActiveSpreadsheet().getSheetByName("Sheet1");
  const data = sheet.getDataRange().getValues();
  let reviewCount = 0;

  for (let i = 1; i < data.length; i++) {
    const status = String(data[i][6] || "").trim().toLowerCase();
    if (status === "review") {
      reviewCount++;
    }
  }

  if (reviewCount === 0) {
    safeNotify("No rows are currently marked 'Review' in Column G.");
    return;
  }

  dispatchGitHubEvent("send_approval_notifications", false);
}

/**
 * Menu Step 5: Trigger Stage 2 in generate_and_publish.py to schedule 'Approved' videos on YouTube.
 */
function manualScheduleApprovedVideos() {
  dispatchGitHubEvent("build_daily_video", false);
}

function triggerGitHubAction(silent = false) {
  dispatchGitHubEvent("build_daily_video", silent);
}

function dispatchGitHubEvent(eventType, silent = false) {
  const GITHUB_PAT = String(
    PropertiesService.getScriptProperties().getProperty("GITHUB_PAT") || ""
  ).trim();
  if (!GITHUB_PAT) {
    if (!silent) safeNotify("Error: GITHUB_PAT is missing in Project Settings > Script Properties.");
    throw new Error("GITHUB_PAT is missing in Script Properties.");
  }

  const owner = String(REPO_OWNER).trim();
  const repo = String(REPO_NAME).trim();
  const url = `https://api.github.com/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/dispatches`;

  const options = {
    method: "post",
    contentType: "application/json",
    headers: {
      Authorization: `Bearer ${GITHUB_PAT}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "BibleStudyAppsScript/1.0",
    },
    payload: JSON.stringify({ event_type: String(eventType).trim() }),
    muteHttpExceptions: true,
  };

  let lastError = "";
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      const response = UrlFetchApp.fetch(url, options);
      const code = response.getResponseCode();
      if (code >= 200 && code < 300) {
        if (!silent) safeNotify(`GitHub Action (${eventType}) triggered successfully!`);
        return;
      }
      lastError = `HTTP ${code}: ${response.getContentText()}`;
      // Do not retry auth/not-found errors (401, 403, 404, 422)
      if (code >= 400 && code < 500 && code !== 429) {
        break;
      }
    } catch (err) {
      lastError = err.message || String(err);
    }

    if (attempt < 3) {
      Utilities.sleep(attempt * 2000);
    }
  }

  if (!silent) safeNotify("Error triggering GitHub: " + lastError);
  throw new Error("GitHub dispatch failed: " + lastError);
}

function fillMissingReadyDates() {
  const sheet = SpreadsheetApp.getActiveSpreadsheet().getSheetByName("Sheet1");
  const lastRow = sheet.getLastRow();
  if (lastRow < 2) return;

  let updatedCount = 0;
  let lastMedia = null;

  for (let r = 2; r <= lastRow; r++) {
    const titleVal = String(sheet.getRange(r, 2).getValue() || "").trim();
    if (!titleVal) continue;

    const statusCell = sheet.getRange(r, 7);
    const briefCell = sheet.getRange(r, 11);
    const themeCell = sheet.getRange(r, 13);
    const voiceCell = sheet.getRange(r, 14);
    const status = String(statusCell.getValue() || "").trim();

    if (status === "" || status === "Not Started") {
      statusCell.setValue("Ready");
    }

    if (
      String(statusCell.getValue()).trim() === "Ready" &&
      (
        !String(briefCell.getValue() || "").trim() ||
        !String(themeCell.getValue() || "").trim() ||
        !String(voiceCell.getValue() || "").trim()
      )
    ) {
      lastMedia = applyTemplateAndDriveMedia(sheet, r);
      updatedCount++;
    }
  }

  // Enforce 1 study per day across all Ready rows
  assignOnePerDayDates(sheet, 0);

  if (updatedCount > 0) {
    const mediaMsg = lastMedia
      ? `\nDrive Backgrounds found: ${lastMedia.bgCount} (Last selected: ${lastMedia.bgFileName || "NONE"})\n` +
        `Drive Soundtracks found: ${lastMedia.musicCount} (Last selected: ${lastMedia.musicFileName || "NONE"})`
      : "";
    safeNotify(
      `Updated ${updatedCount} Ready row(s) with rotated Creative Briefs & Templates, and spaced Ready dates 1 per day.${mediaMsg}`
    );
  } else {
    safeNotify(
      "Rebalanced Ready dates to 1 study per day (all Creative Briefs, Themes, and Voice Styles already assigned)."
    );
  }
}

function resetBriefCounter() {
  PropertiesService.getScriptProperties().setProperty("LAST_BRIEF_ROW", "1");
  safeNotify("Creative Brief rotation reset. The next study will use Row 2 of CreativeBriefs.");
}

function resetTemplateCounter() {
  const props = PropertiesService.getScriptProperties();
  props.setProperty("LAST_TEMPLATE_ROW", "1");
  props.setProperty("LAST_BG_INDEX", "-1");
  props.setProperty("LAST_MUSIC_INDEX", "-1");
  safeNotify("Template row rotation reset to Row 2, and Drive image/soundtrack counters reset.");
}

function resetMediaCounters() {
  const props = PropertiesService.getScriptProperties();
  props.setProperty("LAST_BG_INDEX", "-1");
  props.setProperty("LAST_MUSIC_INDEX", "-1");
  safeNotify("Drive background image and soundtrack counters reset to start from the first file.");
}

function setupAutomaticTriggers() {
  const triggers = ScriptApp.getProjectTriggers();
  for (let i = 0; i < triggers.length; i++) {
    if (triggers[i].getHandlerFunction() === "runFullPipelineOneGo") {
      ScriptApp.deleteTrigger(triggers[i]);
    }
  }

  ScriptApp.newTrigger("runFullPipelineOneGo").timeBased().everyHours(6).create();
  Logger.log("Automated pipeline trigger successfully created for runFullPipelineOneGo.");
}

function removeAutomaticTriggers() {
  const triggers = ScriptApp.getProjectTriggers();
  for (let i = 0; i < triggers.length; i++) {
    if (triggers[i].getHandlerFunction() === "runFullPipelineOneGo") {
      ScriptApp.deleteTrigger(triggers[i]);
    }
  }
  Logger.log("All pipeline triggers removed.");
}

function onEdit(e) {
  if (!e || !e.range) return;
  const sheet = e.range.getSheet();
  if (sheet.getName() !== "Sheet1") return;

  const startRow = e.range.getRow();
  const numRows = e.range.getNumRows();
  const startCol = e.range.getColumn();
  const endCol = startCol + e.range.getNumColumns() - 1;
  if (startRow < 2 || startCol > 2 || endCol < 1) return;

  for (let r = startRow; r < startRow + numRows; r++) {
    const idVal = sheet.getRange(r, 1).getValue();
    const titleVal = sheet.getRange(r, 2).getValue();
    if (!idVal && !titleVal) continue;

    const statusCell = sheet.getRange(r, 7);
    const dateCell = sheet.getRange(r, 8);
    if (statusCell.getValue() !== "" || dateCell.getValue() !== "") continue;

    const sameDayPublish = new Date(Date.now() + 30 * 60 * 1000);
    statusCell.setValue("Ready");
    dateCell.setValue(formatSAST(sameDayPublish));
    applyTemplateAndDriveMedia(sheet, r);
  }
}

/**
 * Serves the Multi-Card HTML Review Dashboard showing all rows in "Pending Review",
 * AND handles direct ?row=X&action=approve|reject clicks from Gmail review alerts.
 */
function doGet(e) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const sheet = ss.getSheetByName("Sheet1");
  const params = (e && e.parameter) ? e.parameter : {};
  const FALLBACK_EXEC_URL = "https://script.google.com/macros/s/AKfycbyt-FRUfCirWOXe2J-mIf_UIMdDkfBpLsgoaQv_XQUlTqSIDy6eMPH7-dZj5Ma4D9Fm8A/exec";

  // 1. Handle direct Approve / Reject action links clicked from Gmail notification emails
  if (params.row && params.action) {
    const targetRow = parseInt(params.row, 10);
    const action = String(params.action).trim().toLowerCase();
    if (targetRow >= 2 && (action === "approve" || action === "reject")) {
      const resultMsg = processReviewDecision(
        targetRow,
        action === "approve" ? "approve" : "disapprove",
        params.feedback || ""
      );
      const title = String(sheet.getRange(targetRow, 2).getValue() || "Untitled Study");
      const queueUrl = ScriptApp.getService().getUrl() || FALLBACK_EXEC_URL;

      const htmlResponse = `
        <!DOCTYPE html>
        <html>
        <head>
          <base target="_top">
          <meta name="viewport" content="width=device-width, initial-scale=1">
          <title>Review Decision Recorded</title>
          <style>
            body { font-family: 'Segoe UI', Arial, sans-serif; background: #0f172a; color: #f8fafc; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; padding: 20px; }
            .box { background: #1e293b; border: 1px solid #334155; border-radius: 14px; max-width: 480px; width: 100%; padding: 28px; text-align: center; box-shadow: 0 12px 28px rgba(0,0,0,0.45); }
            h2 { color: #f4ead4; margin-top: 0; }
            p { color: #cbd5e1; font-size: 15px; line-height: 1.5; }
            a.btn { display: inline-block; margin-top: 18px; background: #2563eb; color: #fff; text-decoration: none; padding: 12px 20px; border-radius: 8px; font-weight: bold; }
          </style>
        </head>
        <body>
          <div class="box">
            <h2>${title} (Row ${targetRow})</h2>
            <p style="color:#38bdf8;font-weight:bold;">${resultMsg}</p>
            <p style="font-size:13px;color:#94a3b8;">You can safely close this tab, or open the full queue below.</p>
            <a class="btn" href="${queueUrl}" target="_top">Open Full Approval Queue</a>
          </div>
        </body>
        </html>
      `;
      return HtmlService.createHtmlOutput(htmlResponse)
        .setTitle("Bible Study Review Decision")
        .setXFrameOptionsMode(HtmlService.XFrameOptionsMode.ALLOWALL)
        .addMetaTag("viewport", "width=device-width, initial-scale=1");
    }
  }

  // 2. Gather all rows currently in "Pending Review"
  const data = sheet.getDataRange().getValues();
  const pendingItems = [];

  for (let i = 1; i < data.length; i++) {
    const status = String(data[i][6] || "").trim().toLowerCase(); // Column G: Video Status
    if (status === "pending review") {
      const rawDate = data[i][7]; // Column H: Scheduled Date
      const scheduledDate = rawDate instanceof Date
        ? Utilities.formatDate(rawDate, "Africa/Johannesburg", "yyyy-MM-dd'T'HH:mm:ss'+02:00'")
        : String(rawDate || "");
      const ytUrl = String(data[i][9] || "").trim(); // Column J: YouTube URL
      const videoId = extractYouTubeId(ytUrl);

      const videoFormat = String(data[i][8] || "").trim().toLowerCase(); // Column I: Video Format
      const isShort = videoFormat === "short";
      const detailsText = String(data[i][5] || ""); // Column F: Details
      const briefText = String(data[i][10] || ""); // Column K: Creative Brief
      const parentMatch = (detailsText + " " + briefText).match(
        /https?:\/\/(?:www\.|m\.)?(?:youtube\.com\/(?:watch\?[^\s"'<>]+|shorts\/[A-Za-z0-9_-]{11})|youtu\.be\/[A-Za-z0-9_-]{11})/
      );
      const parentUrl = isShort && parentMatch ? parentMatch[0].replace(/[.,;:!?)\]}]+$/, "") : "";
      const parentId = extractYouTubeId(parentUrl);

      let parentTitle = "";
      if (parentId) {
        for (let r = 1; r < data.length; r++) {
          if (extractYouTubeId(data[r][9]) === parentId) {
            parentTitle = String(data[r][1] || "").trim();
            break;
          }
        }
      }

      pendingItems.push({
        row: i + 1,
        title: String(data[i][1] || "Untitled Study"),
        category: String(data[i][2] || "General"),
        scripture: String(data[i][3] || ""),
        scheduledDate: scheduledDate,
        videoId: videoId,
        ytUrl: ytUrl,
        socialPost: String(data[i][16] || ""),
        isShort: isShort,
        studioEditUrl: videoId ? "https://studio.youtube.com/video/" + videoId + "/edit" : "",
        parentId: parentId,
        parentTitle: parentTitle || "Parent Full Devotional"
      });
    }
  }

  pendingItems.reverse();

  const template = HtmlService.createTemplateFromFile("ReviewPage");
  template.pendingItems = pendingItems;

  return template
    .evaluate()
    .setTitle("Bible Study Video Approvals (" + pendingItems.length + ")")
    .setXFrameOptionsMode(HtmlService.XFrameOptionsMode.ALLOWALL)
    .addMetaTag("viewport", "width=device-width, initial-scale=1");
}

/**
 * Extracts a clean 11-character YouTube Video ID from watch, youtu.be, or shorts URLs.
 */
function extractYouTubeId(url) {
  const str = String(url || "").trim();
  if (!str) return "";
  const match = str.match(/(?:v=|youtu\.be\/|shorts\/|embed\/)([A-Za-z0-9_-]{11})/);
  if (match) return match[1];
  if (/^[A-Za-z0-9_-]{11}$/.test(str)) return str;
  return "";
}

/**
 * Handles Approve or Reject button clicks for an individual card in the Approval Queue.
 */
function processReviewDecision(row, decision, feedback) {
  const sheet = SpreadsheetApp.getActiveSpreadsheet().getSheetByName("Sheet1");
  if (decision === "approve") {
    sheet.getRange(row, 7).setValue("Approved");
    if (typeof triggerGitHubAction === "function") {
      triggerGitHubAction(true); // Silent repository_dispatch -> build_daily_video (Stage 2)
    }
    return "✅ Approved! GitHub Actions is now scheduling Row " + row + " on YouTube.";
  } else {
    sheet.getRange(row, 7).setValue("Rejected");
    if (feedback && String(feedback).trim()) {
      const currentBrief = String(sheet.getRange(row, 11).getValue() || "");
      sheet.getRange(row, 11).setValue(
        (currentBrief ? currentBrief + " | " : "") + "Revision: " + String(feedback).trim()
      );
    }
    return "❌ Rejected. Revision notes saved to Column K.";
  }
}
