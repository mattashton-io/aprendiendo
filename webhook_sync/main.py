"""
Cloud Run Drive-to-GCS & SKILLS.md Auto-Sync Webhook for Aprendiendo.

Supports:
- POST /webhook/drive   : Google Drive API push notifications (files.watch)
- POST /sync/drive      : On-demand or Cloud Scheduler sync trigger
- POST /watch/register  : Register/renew the Drive API files.watch channel
- GET  /health          : Health check

When new recordings (MP4/M4A/MP3/WAV) or lesson files (PDF/JPG/PNG) appear in
the configured Google Drive folder, this service:
1. Downloads the file from Drive and uploads it to GCS under raw/<category>/
2. Parses lessons learned using Gemini 4 Hydrogen (Interactions API) and saves
   the Markdown summary to GCS under parsed/<category>/<slug>.md
3. Re-synthesizes and updates gs://<bucket>/SKILLS.md with the new learnings
"""

import io
import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import google.auth
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from google import genai
from google.cloud import storage
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from ingest_lessons import (
    DEFAULT_BUCKET,
    DEFAULT_PROJECT_ID,
    SUPPORTED_EXTENSIONS,
    guess_mime,
    parse_artifact_with_gemini,
    resolve_gemini_api_key,
    slugify,
    synthesize_skills_markdown,
)

load_dotenv()

app = Flask(__name__)

PROJECT_ID = os.getenv("GCP_PROJECT_ID", DEFAULT_PROJECT_ID)
BUCKET_NAME = os.getenv("GCS_LESSONS_BUCKET", DEFAULT_BUCKET)
WEBHOOK_SECRET_TOKEN = os.getenv("DRIVE_WEBHOOK_TOKEN", "")
MANIFEST_BLOB = "sync/drive_manifest.json"
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]


def _extract_drive_folder_id(raw: str) -> str:
    """Accept either a bare Drive folder ID or a full Google Drive folder URL."""
    val = (raw or "").strip()
    if not val:
        return ""
    match = re.search(r"/folders/([a-zA-Z0-9_-]+)", val)
    if match:
        return match.group(1)
    # Strip query string / trailing slash if someone passed a partial path
    return val.split("?")[0].rstrip("/")


DRIVE_FOLDER_ID = _extract_drive_folder_id(os.getenv("DRIVE_FOLDER_ID", ""))


def _get_storage_bucket() -> storage.Bucket:
    client = storage.Client(
        project=PROJECT_ID,
        client_options={"quota_project_id": PROJECT_ID},
    )
    return client.bucket(BUCKET_NAME)


def _get_drive_service():
    creds, _ = google.auth.default(scopes=DRIVE_SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _load_manifest(bucket: storage.Bucket) -> dict[str, Any]:
    blob = bucket.blob(MANIFEST_BLOB)
    if blob.exists():
        return json.loads(blob.download_as_text(encoding="utf-8"))
    return {"processed_files": {}, "last_sync": None}


def _save_manifest(bucket: storage.Bucket, manifest: dict[str, Any]) -> None:
    manifest["last_sync"] = datetime.now(timezone.utc).isoformat()
    bucket.blob(MANIFEST_BLOB).upload_from_string(
        json.dumps(manifest, indent=2),
        content_type="application/json",
    )


def _category_for_filename(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    kind = SUPPORTED_EXTENSIONS.get(ext)
    if kind in ("video", "audio"):
        return "recordings"
    if "vocab" in filename.lower():
        return "vocab"
    return "sessions"


FOLDER_MIME = "application/vnd.google-apps.folder"


def _list_drive_files_recursive(
    drive,
    root_folder_id: str,
    category_override: str | None = None,
) -> list[tuple[dict[str, Any], str]]:
    """Recursively list files under root_folder_id, preserving top-level subfolder as category."""
    results: list[tuple[dict[str, Any], str]] = []
    query = f"'{root_folder_id}' in parents and trashed = false"
    page_token = None

    while True:
        resp = (
            drive.files()
            .list(
                q=query,
                fields="nextPageToken, files(id, name, mimeType, modifiedTime, md5Checksum, size)",
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        for item in resp.get("files", []):
            if item.get("mimeType") == FOLDER_MIME:
                sub_category = category_override or slugify(item["name"]).lower()
                results.extend(_list_drive_files_recursive(drive, item["id"], sub_category))
            else:
                cat = category_override or _category_for_filename(item["name"])
                results.append((item, cat))

        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    return results


def sync_drive_folder_to_gcs(folder_id: str) -> dict[str, Any]:
    """Pull new/updated files (including subfolders) from Drive -> GCS -> Gemini parse -> SKILLS.md."""
    folder_id = _extract_drive_folder_id(folder_id)
    if not folder_id:
        raise ValueError("DRIVE_FOLDER_ID environment variable is not set.")

    drive = _get_drive_service()
    bucket = _get_storage_bucket()
    manifest = _load_manifest(bucket)
    processed: dict[str, str] = manifest.setdefault("processed_files", {})

    files_with_cat = _list_drive_files_recursive(drive, folder_id)

    new_files: list[tuple[dict[str, Any], str, str]] = []
    for f, category in files_with_cat:
        name = f["name"]
        ext = Path(name).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            continue
        version_sig = f.get("md5Checksum") or f.get("modifiedTime", "")
        if processed.get(f["id"]) == version_sig:
            continue
        new_files.append((f, category, version_sig))

    if not new_files:
        return {"status": "up_to_date", "new_files": 0, "checked_files": len(files_with_cat)}

    api_key = resolve_gemini_api_key()
    genai_client = genai.Client(api_key=api_key, http_options={"timeout": 300_000})

    synced: list[dict[str, str]] = []
    errors: list[str] = []

    with tempfile.TemporaryDirectory(prefix="aprendiendo-drive-") as tmpdir:
        for f, category, version_sig in new_files:
            file_id = f["id"]
            filename = f["name"]
            local_path = Path(tmpdir) / filename

            try:
                req = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
                with io.FileIO(local_path, "wb") as fh:
                    downloader = MediaIoBaseDownload(fh, req, chunksize=10 * 1024 * 1024)
                    done = False
                    while not done:
                        _, done = downloader.next_chunk()

                # 1. Upload raw recording/artifact to GCS
                raw_gcs_path = f"raw/{category}/{filename}"
                bucket.blob(raw_gcs_path).upload_from_filename(
                    str(local_path), content_type=guess_mime(local_path)
                )

                # 2. Parse with Gemini 4 Hydrogen -> Markdown in GCS
                md_body = parse_artifact_with_gemini(genai_client, local_path, category)
                parsed_gcs_path = f"parsed/{category}/{slugify(filename)}.md"
                full_md = (
                    f"# {filename}\n\n"
                    f"- **Category:** `{category}`\n"
                    f"- **Source:** Google Drive (`{file_id}`)\n"
                    f"- **GCS Raw URI:** `gs://{BUCKET_NAME}/{raw_gcs_path}`\n"
                    f"- **Parsed At:** `{datetime.now(timezone.utc).isoformat()}`\n\n---\n\n"
                    f"{md_body}\n"
                )
                bucket.blob(parsed_gcs_path).upload_from_string(
                    full_md, content_type="text/markdown; charset=utf-8"
                )

                processed[file_id] = version_sig
                synced.append(
                    {
                        "file": filename,
                        "raw_uri": f"gs://{BUCKET_NAME}/{raw_gcs_path}",
                        "parsed_uri": f"gs://{BUCKET_NAME}/{parsed_gcs_path}",
                    }
                )
            except Exception as exc:
                errors.append(f"{filename}: {exc}")

    # 3. Re-synthesize SKILLS.md in GCS if any new artifacts were parsed
    skills_updated = False
    if synced:
        storage_client = storage.Client(
            project=PROJECT_ID,
            client_options={"quota_project_id": PROJECT_ID},
        )
        parsed_docs: dict[str, str] = {}
        for blob in storage_client.list_blobs(BUCKET_NAME, prefix="parsed/"):
            if blob.name.endswith(".md") and not blob.name.endswith("INDEX.md"):
                parsed_docs[blob.name] = blob.download_as_text(encoding="utf-8")

        skills_md = synthesize_skills_markdown(genai_client, parsed_docs)
        bucket.blob("SKILLS.md").upload_from_string(
            skills_md + "\n", content_type="text/markdown; charset=utf-8"
        )
        skills_updated = True
        _save_manifest(bucket, manifest)

    return {
        "status": "synced",
        "synced_count": len(synced),
        "synced": synced,
        "skills_updated": skills_updated,
        "skills_uri": f"gs://{BUCKET_NAME}/SKILLS.md",
        "errors": errors,
    }


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "bucket": BUCKET_NAME, "folder_configured": bool(DRIVE_FOLDER_ID)})


@app.route("/webhook/drive", methods=["POST"])
def drive_webhook():
    """Handle Google Drive API push notifications."""
    if WEBHOOK_SECRET_TOKEN:
        token = request.headers.get("X-Goog-Channel-Token", "")
        if token != WEBHOOK_SECRET_TOKEN:
            return jsonify({"error": "Invalid channel token"}), 403

    resource_state = request.headers.get("X-Goog-Resource-State", "")
    if resource_state == "sync":
        # Initial handshake confirmation from Google Drive
        return jsonify({"status": "acknowledged"}), 200

    try:
        result = sync_drive_folder_to_gcs(DRIVE_FOLDER_ID)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/sync/drive", methods=["POST"])
def manual_sync():
    """Manual or Cloud Scheduler sync trigger."""
    payload = request.get_json(silent=True) or {}
    folder_id = payload.get("folder_id") or DRIVE_FOLDER_ID
    try:
        result = sync_drive_folder_to_gcs(folder_id)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/watch/register", methods=["POST"])
def register_watch():
    """Register or renew a Google Drive API files.watch channel for the folder."""
    payload = request.get_json(silent=True) or {}
    folder_id = _extract_drive_folder_id(payload.get("folder_id") or DRIVE_FOLDER_ID)
    webhook_url = payload.get("webhook_url") or os.getenv("WEBHOOK_PUBLIC_URL", "")

    if not folder_id or not webhook_url:
        return jsonify({"error": "folder_id and webhook_url (or WEBHOOK_PUBLIC_URL) are required"}), 400

    try:
        drive = _get_drive_service()
        body: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "type": "web_hook",
            "address": f"{webhook_url.rstrip('/')}/webhook/drive",
        }
        if WEBHOOK_SECRET_TOKEN:
            body["token"] = WEBHOOK_SECRET_TOKEN

        channel = (
            drive.files()
            .watch(fileId=folder_id, body=body, supportsAllDrives=True)
            .execute()
        )
        return jsonify({"status": "watching", "channel": channel}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")), debug=False)
