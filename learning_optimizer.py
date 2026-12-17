"""
Log-Driven Learning Optimizer & Daily Progress Rollup for Aprendiendo.

1. Aggregates recent missed exercises (across all 6 FSRS practice modules) and
   recent session reflections (`parsed/app_sessions/`, `parsed/daily_progress/`)
   into a concise prompt signal injected into TutorRole & adaptive card generation.
2. Runs daily rollups (`run_daily_rollup`): offloads daily practice counters +
   raw chat session JSONL logs into supplemental Markdown files under
   `gs://<bucket>/parsed/daily_progress/` and re-synthesizes `SKILLS.md`.
"""

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from google import genai
from google.cloud import storage

from ingest_lessons import DEFAULT_BUCKET, DEFAULT_PROJECT_ID, synthesize_skills_markdown

APP_TIMEZONE = os.getenv("APP_TIMEZONE", "America/New_York")
ROLLUP_MODEL = os.getenv("GEMINI_ROLLUP_MODEL", "gemini-3.5-flash-lite")
LOCAL_SKILLS_PATH = Path(__file__).parent / "SKILLS.md"

_OPT_CACHE: dict[str, Any] = {"text": "", "loaded_at": 0.0}


def today_local_str() -> str:
    return datetime.now(ZoneInfo(APP_TIMEZONE)).strftime("%Y-%m-%d")


def _get_storage_client(project_id: str) -> storage.Client:
    return storage.Client(
        project=project_id,
        client_options={"quota_project_id": project_id},
    )


def build_optimization_context(
    bucket_name: str = DEFAULT_BUCKET,
    project_id: str = DEFAULT_PROJECT_ID,
    cache_ttl: int = 300,
    force_refresh: bool = False,
) -> str:
    """
    Build a concise, high-signal summary of Matt's recent logged mistakes,
    weakest FSRS rules, and recent daily/app session takeaways to guide
    future Tutor responses and adaptive exercise generation.
    """
    now = time.time()
    if not force_refresh and _OPT_CACHE["text"] and (now - _OPT_CACHE["loaded_at"]) < cache_ttl:
        return _OPT_CACHE["text"]

    lines: list[str] = []
    try:
        sc = _get_storage_client(project_id)
        bucket = sc.bucket(bucket_name)

        # 1. Inspect FSRS practice module states for weak rules & recent missed sentences
        weak_summary: list[str] = []
        recent_misses: list[str] = []
        for blob in sc.list_blobs(bucket_name, prefix="state/"):
            if not blob.name.endswith("_fsrs.json"):
                continue
            try:
                data = json.loads(blob.download_as_text(encoding="utf-8", timeout=6))
            except Exception:
                continue

            mod_label = blob.name.replace("state/", "").replace("practice_", "").replace("_fsrs.json", "")
            for rule, counts in (data.get("rule_stats") or {}).items():
                total = counts.get("total", 0)
                correct = counts.get("correct", 0)
                if total >= 2 and (correct / total) < 0.8:
                    weak_summary.append(
                        f"- `{mod_label}` / `{rule}`: {round((correct / total) * 100)}% ({correct}/{total})"
                    )
            for missed in (data.get("recent_missed") or [])[-3:]:
                sent = missed.get("full_sentence", "")
                if sent:
                    recent_misses.append(
                        f"- [{mod_label}] {sent} (chose `{missed.get('choice')}`, correct `{missed.get('answer')}`)"
                    )

        if weak_summary:
            lines.append("Weakest Practice Rules (prioritize weaving these into conversation & drills):")
            lines.extend(weak_summary[:8])

        if recent_misses:
            lines.append("\nRecent Missed Practice Sentences (re-test these patterns naturally):")
            lines.extend(recent_misses[-6:])

        # 2. Pull top 3 most recent app_sessions / daily_progress Markdown notes
        recent_notes = [
            b
            for b in sc.list_blobs(bucket_name, prefix="parsed/")
            if (b.name.startswith("parsed/app_sessions/") or b.name.startswith("parsed/daily_progress/"))
            and b.name.endswith(".md")
        ]
        recent_notes.sort(key=lambda b: b.name, reverse=True)
        if recent_notes:
            lines.append("\nRecent Session & Daily Progress Highlights:")
            for b in recent_notes[:3]:
                try:
                    txt = b.download_as_text(encoding="utf-8", timeout=6)
                    # Strip YAML frontmatter & transcript for compact prompt injection
                    if txt.startswith("---"):
                        parts = txt.split("---", 2)
                        txt = parts[2] if len(parts) >= 3 else txt
                    txt = txt.split("## Full Transcript")[0].strip()
                    lines.append(f"### {b.name}\n{txt[:900]}")
                except Exception:
                    continue
    except Exception:
        pass

    result = "\n".join(lines).strip()
    _OPT_CACHE["text"] = result
    _OPT_CACHE["loaded_at"] = now
    return result


def run_daily_rollup(
    *,
    genai_client: genai.Client,
    practice_registry: Any,
    bucket_name: str = DEFAULT_BUCKET,
    project_id: str = DEFAULT_PROJECT_ID,
    target_date: Optional[str] = None,
    refresh_skills: bool = True,
) -> dict[str, Any]:
    """
    Offload all daily practice progress & raw chat JSONL logs into supplemental
    Markdown files under `parsed/daily_progress/`, reset daily counters, and
    re-synthesize `SKILLS.md` in GCS.
    """
    date_str = target_date or today_local_str()
    sc = _get_storage_client(project_id)
    bucket = sc.bucket(bucket_name)

    offloaded_files: list[str] = []

    # 1. Offload & reset daily counters across all 6 practice modules
    for mod in practice_registry.list_modules():
        engine = practice_registry.get(mod["id"])
        offload_path = engine.offload_and_reset_daily(force_date=date_str)
        if offload_path:
            offloaded_files.append(offload_path)

    # 2. Summarize raw chat session JSONL logs for target_date (if any)
    chat_turns: list[dict[str, Any]] = []
    for blob in sc.list_blobs(bucket_name, prefix=f"logs/sessions/{date_str}/"):
        if not blob.name.endswith(".jsonl"):
            continue
        try:
            for line in blob.download_as_text(encoding="utf-8").splitlines():
                if line.strip():
                    chat_turns.append(json.loads(line))
        except Exception:
            continue

    if chat_turns:
        transcript_lines = []
        for idx, t in enumerate(chat_turns[-40:], start=1):
            u = (t.get("user_input") or "").strip()
            a = (t.get("tutor_response") or "").strip()
            if u or a:
                transcript_lines.append(
                    f"Turn {idx} [{t.get('persona', 'coach')}/{t.get('activity_mode', 'chat')}]: "
                    f"Matt: {u} | Tutor: {a}"
                )

        summary_prompt = (
            f"Summarize Matt's daily Aprendiendo Spanish chat logs for {date_str} "
            f"({len(chat_turns)} turns) into concise Markdown:\n"
            "## Daily Highlights\n## Grammar & Vocabulary Practiced\n## Observed Slips & Focus for Tomorrow\n\n"
            + "\n".join(transcript_lines)
        )
        interaction = genai_client.interactions.create(
            model=ROLLUP_MODEL,
            system_instruction="You are a concise Spanish learning analyst writing a daily progress log for Obsidian and SKILLS.md.",
            input=summary_prompt,
            generation_config={"thinking_level": "low"},
            store=False,
            timeout=60.0,
        )
        body = (interaction.output_text or "").strip()
        chat_md = (
            "---\n"
            f'title: "Daily Chat Progress — {date_str}"\n'
            "type: daily-progress\n"
            f"date: {date_str}\n"
            f"turns: {len(chat_turns)}\n"
            "tags: [spanish, daily-progress, chat-log]\n"
            "---\n\n"
            f"# Daily Chat Progress — {date_str} ({len(chat_turns)} turns)\n\n"
            "- **Related:** [[00-Aprendiendo-Dashboard]], [[SKILLS]]\n\n"
            f"{body}\n"
        )
        chat_path = f"parsed/daily_progress/{date_str}_chat_summary.md"
        bucket.blob(chat_path).upload_from_string(
            chat_md, content_type="text/markdown; charset=utf-8"
        )
        offloaded_files.append(chat_path)

    # 3. Re-synthesize SKILLS.md incorporating all parsed Wyzant + app_sessions + daily_progress
    skills_updated = False
    if refresh_skills and offloaded_files:
        parsed_docs: dict[str, str] = {}
        for blob in sc.list_blobs(bucket_name, prefix="parsed/"):
            if blob.name.endswith(".md") and not blob.name.endswith("INDEX.md"):
                parsed_docs[blob.name] = blob.download_as_text(encoding="utf-8")
        skills_md = synthesize_skills_markdown(genai_client, parsed_docs)
        bucket.blob("SKILLS.md").upload_from_string(
            skills_md + "\n", content_type="text/markdown; charset=utf-8"
        )
        try:
            LOCAL_SKILLS_PATH.write_text(skills_md + "\n", encoding="utf-8")
        except Exception:
            pass
        skills_updated = True

    # Invalidate optimization cache so next tutor turn immediately sees fresh signals
    _OPT_CACHE["loaded_at"] = 0.0

    return {
        "status": "completed",
        "date": date_str,
        "offloaded_files": offloaded_files,
        "chat_turns_processed": len(chat_turns),
        "skills_updated": skills_updated,
    }
