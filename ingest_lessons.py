"""
Intelligent lesson ingestion, multimodal parsing, and SKILLS.md synthesis pipeline
for Aprendiendo.

Uploads local lesson artifacts (PDFs, images, audio, video) to Google Cloud Storage,
parses lessons learned with Gemini 4 Hydrogen via the Interactions API, writes structured
Markdown summaries to GCS (and an optional local mirror), and synthesizes a cohesive
SKILLS.md narrative.
"""

import argparse
import base64
import concurrent.futures
import json
import mimetypes
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from google import genai
from google.cloud import storage
from pypdf import PdfReader

load_dotenv()

DEFAULT_PROJECT_ID = os.getenv("GCP_PROJECT_ID", "aprendiendo-517200")
DEFAULT_BUCKET = os.getenv("GCS_LESSONS_BUCKET", "aprendiendo-517200-lessons")
DEFAULT_LESSONS_DIR = Path(__file__).parent / "lessons"
DEFAULT_SKILLS_PATH = Path(__file__).parent / "SKILLS.md"
PARSE_MODEL = os.getenv("GEMINI_PARSE_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")
SYNTHESIS_MODEL = os.getenv("GEMINI_SYNTHESIS_MODEL", "gemini-3.5-flash-lite")


def _create_interaction_with_retry(
    client: genai.Client,
    *,
    model: str,
    system_instruction: str,
    input_payload,
    thinking_level: str = "low",
    fallback_model: Optional[str] = FALLBACK_MODEL,
    max_retries: int = 3,
    timeout: float = 90.0,
):
    """Call client.interactions.create with exponential backoff and optional 429/503 fallback."""
    models_to_try = [model]
    if fallback_model and fallback_model != model:
        models_to_try.append(fallback_model)

    last_exc: Optional[Exception] = None
    for candidate_model in models_to_try:
        for attempt in range(max_retries):
            try:
                return client.interactions.create(
                    model=candidate_model,
                    system_instruction=system_instruction,
                    input=input_payload,
                    generation_config={"thinking_level": thinking_level},
                    store=False,
                    timeout=timeout,
                )
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                # Daily quota / 0-TPM free-tier errors won't recover in seconds — switch immediately
                if "per day" in msg or "0 input tokens" in msg:
                    print(f"    [quota] {candidate_model} hit daily/tier quota; moving to fallback.")
                    break
                is_transient = any(
                    tok in msg
                    for tok in ("503", "429", "unavailable", "high demand", "rate", "timeout", "deadline")
                )
                if not is_transient:
                    raise
                sleep_s = min(2 * (2 ** attempt), 12)
                print(
                    f"    [retry] {candidate_model} attempt {attempt + 1}/{max_retries} "
                    f"transient error; sleeping {sleep_s}s..."
                )
                time.sleep(sleep_s)
        if candidate_model != models_to_try[-1]:
            print(f"    [fallback] Switching from {candidate_model} -> {models_to_try[-1]}")
    raise last_exc  # type: ignore[misc]

SUPPORTED_EXTENSIONS = {
    ".pdf": "document",
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".webp": "image",
    ".mp4": "video",
    ".mov": "video",
    ".webm": "video",
    ".mp3": "audio",
    ".m4a": "audio",
    ".wav": "audio",
}

GEMINI_API_KEY_RESOURCE = os.getenv(
    "GEMINI_API_KEY_RESOURCE",
    "projects/177227006262/locations/global/keys/c319be9b-f3e9-499c-9aed-f2c1dba9513c",
)


def resolve_gemini_api_key() -> str:
    """Resolve Gemini API key from env, Secret Manager, or gcloud API keys."""
    if os.getenv("GEMINI_API_KEY"):
        return os.environ["GEMINI_API_KEY"]

    # Try gcloud API key resource as fallback for local dev
    try:
        res = subprocess.run(
            [
                "gcloud",
                "services",
                "api-keys",
                "get-key-string",
                GEMINI_API_KEY_RESOURCE,
                "--format=json",
                "--quiet",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return json.loads(res.stdout)["keyString"]
    except Exception:
        pass

    raise RuntimeError(
        "GEMINI_API_KEY not found in environment and could not be resolved via gcloud."
    )


def slugify(name: str) -> str:
    stem = Path(name).stem
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_")
    return slug or "artifact"


def guess_mime(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    if mime:
        return mime
    ext = path.suffix.lower()
    fallback = {
        ".pdf": "application/pdf",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".mp4": "video/mp4",
        ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
    }
    return fallback.get(ext, "application/octet-stream")


def extract_pdf_text(path: Path) -> str:
    try:
        reader = PdfReader(str(path))
        chunks = []
        for idx, page in enumerate(reader.pages, start=1):
            txt = (page.extract_text() or "").strip()
            if txt:
                chunks.append(f"--- Page {idx} ---\n{txt}")
        return "\n\n".join(chunks)
    except Exception:
        return ""


def parse_artifact_with_gemini(
    client: genai.Client,
    local_path: Path,
    category: str,
) -> str:
    """Parse a PDF, image, audio, or video lesson artifact into structured Markdown."""
    ext = local_path.suffix.lower()
    kind = SUPPORTED_EXTENSIONS[ext]
    mime_type = guess_mime(local_path)
    filename = local_path.name

    base_instruction = (
        "You are an expert Spanish language curriculum analyst. "
        "Extract structured, accurate learning notes in Markdown from the provided Spanish tutoring artifact. "
        "Include: (1) Topic & Date/Unit if visible, (2) Key Grammar Rules & Patterns, "
        "(3) Core Vocabulary & Expressions (Spanish + English), "
        "(4) Exercises/Examples or Student Strengths & Mistakes observed, and "
        "(5) Takeaways for Future Practice. Be concise, specific, and grounded strictly in the artifact."
    )

    if kind == "document":
        extracted_text = extract_pdf_text(local_path)
        if len(extracted_text) >= 120:
            # Fast path: use extracted text directly
            prompt = (
                f"Artifact: `{filename}` (Category: `{category}`)\n\n"
                f"Extracted PDF text:\n{extracted_text[:45000]}"
            )
            interaction = _create_interaction_with_retry(
                client,
                model=PARSE_MODEL,
                system_instruction=base_instruction,
                input_payload=prompt,
                thinking_level="low",
            )
            return (interaction.output_text or "").strip()

        # Scanned/visual PDF: upload via Gemini Files API
        uploaded = client.files.upload(file=str(local_path))
        try:
            interaction = _create_interaction_with_retry(
                client,
                model=PARSE_MODEL,
                system_instruction=base_instruction,
                input_payload=[
                    {
                        "type": "text",
                        "text": f"Analyze this Spanish lesson PDF `{filename}` (category: `{category}`).",
                    },
                    {
                        "type": "document",
                        "uri": uploaded.uri,
                        "mime_type": uploaded.mime_type or mime_type,
                    },
                ],
                thinking_level="low",
            )
            return (interaction.output_text or "").strip()
        finally:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass

    if kind == "image":
        raw_bytes = local_path.read_bytes()
        b64_data = base64.b64encode(raw_bytes).decode("ascii")
        interaction = _create_interaction_with_retry(
            client,
            model=PARSE_MODEL,
            system_instruction=base_instruction,
            input_payload=[
                {
                    "type": "text",
                    "text": f"Transcribe and summarize all Spanish learning content in image `{filename}` (category: `{category}`).",
                },
                {
                    "type": "image",
                    "data": b64_data,
                    "mime_type": mime_type,
                },
            ],
            thinking_level="low",
        )
        return (interaction.output_text or "").strip()

    if kind in ("video", "audio"):
        session_instruction = (
            "You are an expert Spanish language coach analyzing a live 1-on-1 Wyzant Spanish tutoring recording. "
            "Produce a detailed Markdown summary with these sections:\n"
            "## Session Overview (date, duration/format, main focus)\n"
            "## Grammar & Concepts Covered\n"
            "## Vocabulary & Phrases Practiced\n"
            "## Student Performance (what Matt did well, specific errors/hesitations, pronunciation or conjugation patterns)\n"
            "## Tutor Feedback & Homework / Next Steps\n"
            "Ground every point in what is actually spoken or shown on screen in the recording."
        )
        print(f"  [Files API] Uploading {kind} `{filename}` ({local_path.stat().st_size / (1024*1024):.1f} MB)...")
        uploaded = client.files.upload(file=str(local_path))
        try:
            waited = 0
            while not uploaded.state or uploaded.state.name != "ACTIVE":
                if uploaded.state and uploaded.state.name == "FAILED":
                    raise RuntimeError(f"Gemini file processing failed for {filename}")
                time.sleep(5)
                waited += 5
                uploaded = client.files.get(name=uploaded.name)
                if waited > 600:
                    raise TimeoutError(f"Timed out waiting for {filename} to become ACTIVE")

            interaction = _create_interaction_with_retry(
                client,
                model=PARSE_MODEL,
                system_instruction=session_instruction,
                input_payload=[
                    {
                        "type": kind,
                        "uri": uploaded.uri,
                        "mime_type": uploaded.mime_type or mime_type,
                    },
                    {
                        "type": "text",
                        "text": f"Analyze this Wyzant Spanish tutoring recording `{filename}`.",
                    },
                ],
                thinking_level="medium",
                timeout=300.0,
            )
            return (interaction.output_text or "").strip()
        finally:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass

    raise ValueError(f"Unsupported artifact kind: {kind}")


def upload_raw_if_needed(bucket: storage.Bucket, local_path: Path, gcs_raw_path: str) -> None:
    blob = bucket.blob(gcs_raw_path)
    if not blob.exists():
        blob.upload_from_filename(str(local_path), content_type=guess_mime(local_path))


def synthesize_skills_markdown(
    client: genai.Client,
    parsed_docs: dict[str, str],
    app_context: str = "",
) -> str:
    """Synthesize all parsed lesson Markdown summaries + app context into SKILLS.md."""
    # Group summaries chronologically/thematically so Gemini gets clean structure
    sections = []
    for key in sorted(parsed_docs.keys()):
        sections.append(f"### Source: `{key}`\n{parsed_docs[key]}")

    corpus = "\n\n---\n\n".join(sections)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    system_instruction = (
        "You are an expert Spanish language pedagogy director writing a living progress dossier (`SKILLS.md`) "
        "for a Spanish learner (Matt) who uses both 1-on-1 Wyzant tutoring sessions and the `aprendiendo` AI Spanish Tutor app. "
        "Synthesize ALL provided lesson artifacts (curriculum PDFs, vocab sheets, images, and live Wyzant video recordings) "
        "into a cohesive, honest, encouraging, and deeply actionable narrative."
    )

    prompt = f"""Generate `SKILLS.md` (updated {today}) using the following parsed lesson artifacts and app context.

Required structure:
1. `# Spanish Learning Progress & Skills Profile (SKILLS.md)` with metadata header (Last Updated, Estimated CEFR Level, Primary Sources).
2. `## Executive Progress Narrative` — A cohesive story of Matt's Spanish journey so far, tracing how foundational units (Unit 2 & Unit 3), core grammar milestones (Preterite vs. Imperfect, Direct/Indirect Object Pronouns, `se` constructions, adverbs, familiar commands), vocabulary themes (home/housing, technology, everyday life), and recent live Wyzant sessions (Dec 2026) fit together.
3. `## Curriculum & Grammar Mastery Matrix` — Markdown table mapping each grammar/topic area to Status (`Strong`, `Developing`, `Active Focus`), Evidence (specific lessons/sessions), and Key Nuances.
4. `## Core Vocabulary Domains` — Organized summary of vocabulary domains studied (Housing/La Vivienda, Technology/La Tecnología, Unit 2/3 themes, Verbs that change meaning in Preterite vs. Imperfect, Adverbs, Connectors).
5. `## Insights from Live Wyzant Tutoring Sessions` — Specific observations, strengths, recurring friction points, and tutor feedback from the recorded sessions (`01DEC2026`, `08DEC2026`, etc.).
6. `## Active Growth Areas & Next Milestones` — Prioritized list of 4–6 concrete next targets.
7. `## AI Tutor Directives (For Aprendiendo Tutor Persona)` — Explicit, structured instructions that the `aprendiendo` AI Tutor persona can read directly to tailor conversation difficulty, weave in target grammar/vocab using real-time weather/location context, and give helpful corrections without breaking conversational flow.

App / Agent Context:
{app_context or "Aprendiendo is a conversational Spanish tutor web app (San Diego, CA default context) with Casual (Mexico City, informal tú) and Formal (Madrid, usted/vosotros) personas, using real-time weather and nearby landmarks via MCP."}

Parsed Lesson Summaries ({len(parsed_docs)} artifacts):
{corpus}
"""

    interaction = _create_interaction_with_retry(
        client,
        model=SYNTHESIS_MODEL,
        system_instruction=system_instruction,
        input_payload=prompt,
        thinking_level="high",
        timeout=180.0,
    )
    return (interaction.output_text or "").strip()


def run_pipeline(
    lessons_dir: Path,
    bucket_name: str,
    project_id: str,
    force: bool = False,
    max_workers: int = 6,
    skip_videos: bool = False,
) -> dict:
    api_key = resolve_gemini_api_key()
    genai_client = genai.Client(api_key=api_key, http_options={"timeout": 120_000})
    storage_client = storage.Client(
        project=project_id,
        client_options={"quota_project_id": project_id},
    )
    bucket = storage_client.bucket(bucket_name)

    # Collect all supported files in lessons_dir
    artifacts: list[tuple[Path, str]] = []
    for path in sorted(lessons_dir.rglob("*")):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        rel = path.relative_to(lessons_dir)
        category = rel.parts[0] if len(rel.parts) > 1 else "general"
        if skip_videos and SUPPORTED_EXTENSIONS[path.suffix.lower()] == "video":
            continue
        artifacts.append((path, category))

    print(f"Found {len(artifacts)} supported lesson artifacts in {lessons_dir}")

    # List existing parsed markdown blobs in GCS for idempotency
    existing_parsed = {
        blob.name for blob in storage_client.list_blobs(bucket_name, prefix="parsed/")
    }

    parsed_results: dict[str, str] = {}
    to_parse_fast: list[tuple[Path, str, str]] = []
    to_parse_media: list[tuple[Path, str, str]] = []

    for local_path, category in artifacts:
        rel_str = local_path.relative_to(lessons_dir).as_posix()
        gcs_raw_path = f"raw/{rel_str}"
        gcs_md_path = f"parsed/{category}/{slugify(local_path.name)}.md"

        upload_raw_if_needed(bucket, local_path, gcs_raw_path)

        if not force and gcs_md_path in existing_parsed:
            parsed_results[gcs_md_path] = bucket.blob(gcs_md_path).download_as_text()
            continue

        kind = SUPPORTED_EXTENSIONS[local_path.suffix.lower()]
        if kind in ("video", "audio"):
            to_parse_media.append((local_path, category, gcs_md_path))
        else:
            to_parse_fast.append((local_path, category, gcs_md_path))

    print(
        f"Already parsed in GCS: {len(parsed_results)} | "
        f"To parse (PDF/image): {len(to_parse_fast)} | "
        f"To parse (video/audio): {len(to_parse_media)}"
    )

    def _process_one(item: tuple[Path, str, str]) -> tuple[str, Optional[str], Optional[str]]:
        local_path, category, gcs_md_path = item
        try:
            md_body = parse_artifact_with_gemini(genai_client, local_path, category)
            header = (
                f"# {local_path.name}\n\n"
                f"- **Category:** `{category}`\n"
                f"- **GCS Raw URI:** `gs://{bucket_name}/raw/{local_path.relative_to(lessons_dir).as_posix()}`\n"
                f"- **Parsed At:** `{datetime.now(timezone.utc).isoformat()}`\n\n---\n\n"
            )
            full_md = header + md_body + "\n"
            bucket.blob(gcs_md_path).upload_from_string(
                full_md, content_type="text/markdown; charset=utf-8"
            )
            return gcs_md_path, full_md, None
        except Exception as e:
            return gcs_md_path, None, f"{local_path.name}: {e}"

    errors: list[str] = []

    # 1) Parse PDFs & images in parallel
    if to_parse_fast:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(_process_one, item) for item in to_parse_fast]
            done = 0
            for fut in concurrent.futures.as_completed(futures):
                gcs_md_path, full_md, err = fut.result()
                done += 1
                if err:
                    print(f"  [ERROR] ({done}/{len(to_parse_fast)}) {err}")
                    errors.append(err)
                else:
                    parsed_results[gcs_md_path] = full_md
                    if done % 5 == 0 or done == len(to_parse_fast):
                        print(f"  [PDF/Image] Parsed {done}/{len(to_parse_fast)} ({gcs_md_path})")

    # 2) Parse video/audio recordings sequentially (large uploads)
    for idx, item in enumerate(to_parse_media, start=1):
        print(f"  [Media {idx}/{len(to_parse_media)}] Parsing {item[0].name}...")
        gcs_md_path, full_md, err = _process_one(item)
        if err:
            print(f"  [ERROR] {err}")
            errors.append(err)
        else:
            parsed_results[gcs_md_path] = full_md
            print(f"  [Media {idx}/{len(to_parse_media)}] Saved -> gs://{bucket_name}/{gcs_md_path}")

    # 3) Write an index manifest in GCS
    index_lines = [
        "# Aprendiendo Lessons Index\n",
        f"Updated: `{datetime.now(timezone.utc).isoformat()}`\n",
        f"Total parsed artifacts: **{len(parsed_results)}**\n",
    ]
    for gcs_md_path in sorted(parsed_results.keys()):
        index_lines.append(f"- `gs://{bucket_name}/{gcs_md_path}`")
    bucket.blob("parsed/INDEX.md").upload_from_string(
        "\n".join(index_lines) + "\n", content_type="text/markdown; charset=utf-8"
    )

    # 4) Synthesize SKILLS.md locally and in GCS
    print(f"Synthesizing SKILLS.md from {len(parsed_results)} parsed artifacts...")
    skills_md = synthesize_skills_markdown(genai_client, parsed_results)
    DEFAULT_SKILLS_PATH.write_text(skills_md + "\n", encoding="utf-8")
    bucket.blob("SKILLS.md").upload_from_string(
        skills_md + "\n", content_type="text/markdown; charset=utf-8"
    )
    print(f"Saved SKILLS.md locally ({DEFAULT_SKILLS_PATH}) and to gs://{bucket_name}/SKILLS.md")

    return {
        "total_artifacts": len(artifacts),
        "parsed_count": len(parsed_results),
        "errors": errors,
        "skills_gcs_uri": f"gs://{bucket_name}/SKILLS.md",
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Upload & parse Aprendiendo lessons to GCS and synthesize SKILLS.md"
    )
    parser.add_argument("--lessons-dir", type=Path, default=DEFAULT_LESSONS_DIR)
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument("--project", default=DEFAULT_PROJECT_ID)
    parser.add_argument("--force", action="store_true", help="Re-parse artifacts already in GCS")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--skip-videos", action="store_true")
    args = parser.parse_args()

    result = run_pipeline(
        lessons_dir=args.lessons_dir,
        bucket_name=args.bucket,
        project_id=args.project,
        force=args.force,
        max_workers=args.workers,
        skip_videos=args.skip_videos,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
