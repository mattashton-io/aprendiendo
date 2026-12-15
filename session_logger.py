"""
Structured Session Logging & Recursive Learning Reflection for Aprendiendo.

Logs every turn (text and voice transcripts) to Google Cloud Storage as JSONL
(`logs/sessions/<YYYY-MM-DD>/<session_id>.jsonl`) and generates Obsidian-ready
Markdown session reflections (`parsed/app_sessions/<YYYY-MM-DD>_<persona>_<mode>_<short_id>.md`)
so in-app practice feeds back into SKILLS.md and the local Obsidian vault.
"""

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Optional

from google import genai
from google.cloud import storage

from ingest_lessons import DEFAULT_BUCKET, DEFAULT_PROJECT_ID, synthesize_skills_markdown

REFLECTION_MODEL = os.getenv("GEMINI_REFLECTION_MODEL", "gemini-3.5-flash-lite")

GRAMMAR_WIKILINK_MAP: list[tuple[str, str]] = [
    (r"\bsubjunctive\b|\bsubjuntivo\b", "[[Present-Subjunctive]]"),
    (r"\bpreterite\b|\bpret[eé]rito\b|\bimperfect\b|\bimperfecto\b", "[[Preterite-vs-Imperfect]]"),
    (r"\bdirect object\b|\bindirect object\b|\bDOP\b|\bIOP\b", "[[DOP-and-IOP]]"),
    (r"\baccidental se\b|\bimpersonal se\b|\bconstrucciones con se\b", "[[Se-Constructions]]"),
    (r"\bmandatos\b|\bcommands?\b|\bimperative\b", "[[Commands-Mandatos]]"),
    (r"\bpor\s+vs\.?\s+para\b|\bpor/para\b", "[[Por-vs-Para]]"),
    (r"\badverbios?\b|\badverbs?\b|-mente", "[[Adverbs]]"),
]


def detect_grammar_links(text: str) -> list[str]:
    links: list[str] = []
    for pattern, wikilink in GRAMMAR_WIKILINK_MAP:
        if re.search(pattern, text, flags=re.IGNORECASE) and wikilink not in links:
            links.append(wikilink)
    return links


class SessionLogger:
    """Persists Aprendiendo conversation turns to GCS and reflects on finished sessions."""

    def __init__(
        self,
        bucket_name: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> None:
        self.bucket_name = bucket_name or os.getenv("GCS_LESSONS_BUCKET", DEFAULT_BUCKET)
        self.project_id = project_id or os.getenv("GCP_PROJECT_ID", DEFAULT_PROJECT_ID)
        self._turns_by_session: dict[str, list[dict[str, Any]]] = {}

    def _get_bucket(self) -> Optional[storage.Bucket]:
        try:
            client = storage.Client(
                project=self.project_id,
                client_options={"quota_project_id": self.project_id},
            )
            return client.bucket(self.bucket_name)
        except Exception:
            return None

    def log_turn(
        self,
        *,
        session_id: str,
        persona: str,
        activity_mode: str,
        location: str,
        user_input: str,
        tutor_response: str,
        input_modality: str = "text",
        user_email: str = "",
        interaction_id: Optional[str] = None,
        model_used: str = "",
        latency_ms: int = 0,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        record = {
            "timestamp": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "session_id": session_id,
            "user_email": user_email,
            "persona": persona,
            "activity_mode": activity_mode,
            "location": location,
            "input_modality": input_modality,
            "user_input": user_input,
            "tutor_response": tutor_response,
            "interaction_id": interaction_id,
            "model_used": model_used,
            "latency_ms": latency_ms,
        }
        turns = self._turns_by_session.setdefault(session_id, [])
        turns.append(record)

        # Persist full JSONL snapshot to GCS (safe for Cloud Run multi-request lifecycle)
        bucket = self._get_bucket()
        if bucket is not None:
            try:
                blob_path = f"logs/sessions/{record['date']}/{session_id}.jsonl"
                payload = "\n".join(json.dumps(t, ensure_ascii=False) for t in turns) + "\n"
                bucket.blob(blob_path).upload_from_string(
                    payload, content_type="application/x-ndjson; charset=utf-8"
                )
            except Exception:
                pass
        return record

    def get_session_turns(self, session_id: str) -> list[dict[str, Any]]:
        return list(self._turns_by_session.get(session_id, []))

    def finalize_session(
        self,
        *,
        genai_client: genai.Client,
        session_id: str,
        persona: str = "coach",
        activity_mode: str = "conversation",
        location: str = "San Diego, CA",
        extra_turns: Optional[list[dict[str, str]]] = None,
        refresh_skills: bool = False,
    ) -> dict[str, Any]:
        """Generate an Obsidian-ready reflection Markdown note in GCS and optionally refresh SKILLS.md."""
        turns = self.get_session_turns(session_id)
        if extra_turns:
            now_iso = datetime.now(timezone.utc).isoformat()
            for t in extra_turns:
                turns.append(
                    {
                        "timestamp": t.get("timestamp", now_iso),
                        "persona": persona,
                        "activity_mode": activity_mode,
                        "location": location,
                        "input_modality": t.get("modality", "voice_live"),
                        "user_input": t.get("user", ""),
                        "tutor_response": t.get("tutor", ""),
                    }
                )

        if not turns:
            return {"status": "empty", "message": "No turns recorded for this session."}

        transcript_lines = []
        for idx, t in enumerate(turns, start=1):
            u = (t.get("user_input") or "").strip()
            a = (t.get("tutor_response") or "").strip()
            if u:
                transcript_lines.append(f"**Turn {idx} — Matt ({t.get('input_modality', 'text')}):** {u}")
            if a:
                transcript_lines.append(f"**Turn {idx} — Tutor ({persona}):** {a}")
        transcript_text = "\n\n".join(transcript_lines)

        reflection_prompt = (
            "Analyze this Aprendiendo Spanish coaching session transcript and produce concise Markdown notes:\n"
            "## Session Summary\n"
            "## Grammar Practiced & Corrections Observed\n"
            "## Vocabulary & Expressions Used\n"
            "## Recommended Next Focus\n\n"
            f"Metadata: persona={persona}, mode={activity_mode}, location={location}\n\n"
            f"Transcript:\n{transcript_text}"
        )

        interaction = genai_client.interactions.create(
            model=REFLECTION_MODEL,
            system_instruction=(
                "You are a Spanish pedagogy analyst summarizing an in-app tutoring session "
                "for an Obsidian learning vault and recursive SKILLS.md updates. Be concise and specific."
            ),
            input=reflection_prompt,
            generation_config={"thinking_level": "low"},
            store=False,
            timeout=60.0,
        )
        summary_body = (interaction.output_text or "").strip()

        now = datetime.now(timezone.utc)
        date_str = now.strftime("%Y-%m-%d")
        short_id = re.sub(r"[^a-zA-Z0-9]+", "", session_id)[:8] or now.strftime("%H%M%S")
        grammar_links = detect_grammar_links(summary_body + "\n" + transcript_text)
        links_line = ", ".join(grammar_links) if grammar_links else "[[SKILLS]]"

        obsidian_md = (
            "---\n"
            f'title: "App Session {date_str} ({persona} / {activity_mode})"\n'
            "type: app-session\n"
            f"date: {date_str}\n"
            f"persona: {persona}\n"
            f"activity_mode: {activity_mode}\n"
            f'location: "{location}"\n'
            f"turns: {len(turns)}\n"
            f"tags: [spanish, app-session, {persona}, {activity_mode}]\n"
            "---\n\n"
            f"# App Session — {date_str} (`{persona}` · `{activity_mode}`)\n\n"
            f"- **Related:** [[00-Aprendiendo-Dashboard]], [[SKILLS]], {links_line}\n"
            f"- **Location:** {location}\n"
            f"- **Turns:** {len(turns)}\n\n"
            f"{summary_body}\n\n"
            "---\n\n"
            "## Full Transcript\n\n"
            f"{transcript_text}\n"
        )

        gcs_path = f"parsed/app_sessions/{date_str}_{persona}_{activity_mode}_{short_id}.md"
        gcs_uri = None
        skills_refreshed = False

        bucket = self._get_bucket()
        if bucket is not None:
            bucket.blob(gcs_path).upload_from_string(
                obsidian_md, content_type="text/markdown; charset=utf-8"
            )
            gcs_uri = f"gs://{self.bucket_name}/{gcs_path}"

            if refresh_skills:
                try:
                    storage_client = storage.Client(
                        project=self.project_id,
                        client_options={"quota_project_id": self.project_id},
                    )
                    parsed_docs: dict[str, str] = {}
                    for blob in storage_client.list_blobs(self.bucket_name, prefix="parsed/"):
                        if blob.name.endswith(".md") and not blob.name.endswith("INDEX.md"):
                            parsed_docs[blob.name] = blob.download_as_text(encoding="utf-8")
                    skills_md = synthesize_skills_markdown(genai_client, parsed_docs)
                    bucket.blob("SKILLS.md").upload_from_string(
                        skills_md + "\n", content_type="text/markdown; charset=utf-8"
                    )
                    skills_refreshed = True
                except Exception:
                    skills_refreshed = False

        # Clear in-memory buffer after finalizing
        self._turns_by_session.pop(session_id, None)

        return {
            "status": "saved",
            "gcs_uri": gcs_uri,
            "gcs_path": gcs_path,
            "turns_saved": len(turns),
            "skills_refreshed": skills_refreshed,
            "summary_preview": summary_body[:500],
        }
