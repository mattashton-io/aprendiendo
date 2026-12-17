"""
Obsidian Vault Sync for Aprendiendo (Local + GCS-Only).

Pulls SKILLS.md, all parsed Wyzant lessons/recordings/vocab, and logged
aprendiendo app sessions from Google Cloud Storage (`gs://aprendiendo-517200-lessons`)
into `/Users/matthewashton/Code/aprendiendo/vault/` with YAML frontmatter,
atomic Grammar MOC notes, [[wikilinks]], and a top-level Dashboard MOC.

Usage:
    .venv/bin/python sync_obsidian.py
"""

import argparse
import os
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from google.cloud import storage

from ingest_lessons import DEFAULT_BUCKET, DEFAULT_PROJECT_ID
from session_logger import detect_grammar_links

load_dotenv()

DEFAULT_VAULT_DIR = Path(__file__).parent / "vault"

GRAMMAR_TOPICS: dict[str, dict[str, str]] = {
    "Preterite-vs-Imperfect": {
        "title": "Preterite vs. Imperfect (Pretérito vs. Imperfecto)",
        "status": "Strong",
        "summary": (
            "- **Preterite:** Single completed actions, interrupting events, chronological sequences.\n"
            "- **Imperfect:** Background setting, habitual past actions, age, time, ongoing states (*SIMBA CHEATED*).\n"
            "- **Meaning-changing verbs:** *conocer* (knew vs. met), *saber* (knew vs. found out), "
            "*querer* (wanted vs. tried / refused), *poder* (was able vs. managed to), *tener* (had vs. received)."
        ),
    },
    "Present-Subjunctive": {
        "title": "Present Subjunctive (El Subjuntivo)",
        "status": "Active Focus",
        "summary": (
            "- **Triggers (W.E.I.R.D.O.):** Wishes, Emotions, Impersonal expressions, Recommendations, Doubts, *Ojalá* + change of subject + *que*.\n"
            "- **Indicative vs. Subjunctive boundary:** Factual certainty (*es cierto que, es evidente que*) takes **Indicative**; preference/doubt (*es mejor que, dudo que*) takes **Subjunctive**.\n"
            "- **High-priority irregular stems to drill:** *ponga, haga, diga, tenga, sepa, vaya, explique*."
        ),
    },
    "DOP-and-IOP": {
        "title": "Direct & Indirect Object Pronouns (DOP & IOP)",
        "status": "Strong",
        "summary": (
            "- **Order:** IOP always precedes DOP (`me/te/se/nos/os` + `lo/la/los/las`).\n"
            "- **`le/les` → `se` rule:** Always change `le/les` to `se` before `lo/la/los/las`.\n"
            "- **Placement:** Before conjugated verbs and negative commands; attached to infinitives, gerunds, and affirmative commands (with accent)."
        ),
    },
    "Se-Constructions": {
        "title": "Se Constructions (Impersonal & Accidental Se)",
        "status": "Developing",
        "summary": (
            "- **Impersonal *se*:** 3rd-person singular/plural verb agreeing with the noun (*Se habla español / Se venden casas*).\n"
            "- **Accidental *se*:** `(A + person) + se + IOP + preterite verb`, where the verb agrees in number with the **item affected** (*se me perdió la llave* vs. *se me perdieron las llaves*)."
        ),
    },
    "Commands-Mandatos": {
        "title": "Familiar & Formal Commands (Mandatos)",
        "status": "Developing",
        "summary": (
            "- **Affirmative *tú*:** 3rd-person singular present indicative (irregulars: *ven, di, sal, haz, ten, ve, pon, sé*).\n"
            "- **Negative *tú* & Formal (*usted/ustedes*):** Opposite subjunctive endings (`-ar` → `-e/-en`; `-er/-ir` → `-a/-an`).\n"
            "- **Reflexive/Pronoun attachment:** Attach to affirmative commands with written accent (*súbanse, levántese, dime*); place before negative commands (*no te levantes*)."
        ),
    },
    "Por-vs-Para": {
        "title": "Por vs. Para",
        "status": "Developing",
        "summary": (
            "- ***Por*:** Cause/motive, duration, exchange/price, means of travel/communication, movement *through*.\n"
            "- ***Para*:** Destination, recipient, deadline, goal/purpose (*in order to* + infinitive), opinion (*para mí*).\n"
            "- **Watch Anglicisms:** Avoid literal *por usando* — use infinitive/preposition or gerund cleanly."
        ),
    },
    "Adverbs": {
        "title": "Adverbs & Adverbial Phrases (Adverbios)",
        "status": "Strong",
        "summary": (
            "- **`-mente` formation:** Feminine singular adjective + `-mente`, preserving original accent marks (*fácilmente, rápidamente*).\n"
            "- **Series rule:** Only the final adverb in a list keeps `-mente` (*lenta y cuidadosamente*).\n"
            "- **Common connectors:** *a menudo, a tiempo, apenas, por lo menos, además, de vez en cuando*."
        ),
    },
}


def _wrap_obsidian_frontmatter(
    content: str,
    *,
    title: str,
    note_type: str,
    category: str,
    gcs_uri: str,
) -> str:
    """Ensure a Markdown note has clean Obsidian YAML frontmatter and grammar wikilinks."""
    if content.lstrip().startswith("---\n"):
        return content

    links = detect_grammar_links(content)
    related_str = ", ".join(["[[00-Aprendiendo-Dashboard]]", "[[SKILLS]]", *links])
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    fm = (
        "---\n"
        f'title: "{title.replace(chr(34), chr(39))}"\n'
        f"type: {note_type}\n"
        f"category: {category}\n"
        f"synced: {today}\n"
        f'gcs_uri: "{gcs_uri}"\n'
        f"tags: [spanish, {note_type}, {category}]\n"
        "---\n\n"
        f"> **Related:** {related_str}\n\n"
    )
    return fm + content


def sync_vault(
    vault_dir: Path = DEFAULT_VAULT_DIR,
    bucket_name: str = DEFAULT_BUCKET,
    project_id: str = DEFAULT_PROJECT_ID,
) -> dict:
    storage_client = storage.Client(
        project=project_id,
        client_options={"quota_project_id": project_id},
    )
    bucket = storage_client.bucket(bucket_name)

    dirs = {
        "grammar": vault_dir / "Grammar",
        "recordings": vault_dir / "Lessons" / "Recordings",
        "sessions": vault_dir / "Lessons" / "Sessions",
        "vocab": vault_dir / "Lessons" / "Vocab",
        "app_sessions": vault_dir / "App-Sessions",
        "daily_progress": vault_dir / "Daily-Progress",
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)

    counts = {
        "skills": 0,
        "grammar": 0,
        "recordings": 0,
        "sessions": 0,
        "vocab": 0,
        "app_sessions": 0,
        "daily_progress": 0,
    }
    note_lists: dict[str, list[str]] = {
        k: [] for k in ("recordings", "sessions", "vocab", "app_sessions", "daily_progress")
    }

    # 1. Sync SKILLS.md into vault/SKILLS.md
    skills_blob = bucket.blob("SKILLS.md")
    if skills_blob.exists():
        skills_text = skills_blob.download_as_text(encoding="utf-8")
        wrapped = _wrap_obsidian_frontmatter(
            skills_text,
            title="SKILLS — Spanish Progress Profile",
            note_type="skills-profile",
            category="progress",
            gcs_uri=f"gs://{bucket_name}/SKILLS.md",
        )
        (vault_dir / "SKILLS.md").write_text(wrapped, encoding="utf-8")
        counts["skills"] = 1

    # 2. Sync all parsed/*.md from GCS into Obsidian folders
    for blob in storage_client.list_blobs(bucket_name, prefix="parsed/"):
        if not blob.name.endswith(".md") or blob.name.endswith("INDEX.md"):
            continue
        parts = blob.name.split("/")
        # Expected: parsed/<category>/<file>.md
        category = parts[1] if len(parts) >= 3 else "sessions"
        filename = parts[-1]
        stem = Path(filename).stem
        text = blob.download_as_text(encoding="utf-8")

        if category == "recordings":
            target_dir = dirs["recordings"]
            note_type = "wyzant-recording"
            bucket_key = "recordings"
        elif category == "vocab":
            target_dir = dirs["vocab"]
            note_type = "vocab"
            bucket_key = "vocab"
        elif category == "app_sessions":
            target_dir = dirs["app_sessions"]
            note_type = "app-session"
            bucket_key = "app_sessions"
        elif category == "daily_progress":
            target_dir = dirs["daily_progress"]
            note_type = "daily-progress"
            bucket_key = "daily_progress"
        else:
            target_dir = dirs["sessions"]
            note_type = "lesson-note"
            bucket_key = "sessions"

        wrapped = _wrap_obsidian_frontmatter(
            text,
            title=stem.replace("_", " "),
            note_type=note_type,
            category=category,
            gcs_uri=f"gs://{bucket_name}/{blob.name}",
        )
        (target_dir / filename).write_text(wrapped, encoding="utf-8")
        counts[bucket_key] += 1
        note_lists[bucket_key].append(stem)

    # 3. Generate atomic Grammar MOC notes
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for slug, info in GRAMMAR_TOPICS.items():
        grammar_md = (
            "---\n"
            f'title: "{info["title"]}"\n'
            "type: grammar-moc\n"
            f'status: "{info["status"]}"\n'
            f"updated: {today}\n"
            "tags: [spanish, grammar, b1-b2]\n"
            "---\n\n"
            f"# {info['title']}\n\n"
            f"- **Mastery Status:** `{info['status']}`\n"
            "- **Hub:** [[00-Aprendiendo-Dashboard]] · [[SKILLS]]\n\n"
            "## Key Rules & Patterns\n\n"
            f"{info['summary']}\n\n"
            "## Linked Lessons & Practice\n"
            "> Open Obsidian **Backlinks** for this note to see every Wyzant recording, worksheet, and `aprendiendo` app session referencing this grammar topic.\n"
        )
        (dirs["grammar"] / f"{slug}.md").write_text(grammar_md, encoding="utf-8")
        counts["grammar"] += 1

    # 4. Generate 00-Aprendiendo-Dashboard.md MOC
    grammar_links = "\n".join(
        f"- [[{slug}]] — *{info['status']}*" for slug, info in GRAMMAR_TOPICS.items()
    )
    recording_links = "\n".join(f"- [[{s}]]" for s in sorted(note_lists["recordings"], reverse=True)) or "- *(None yet)*"
    app_session_links = "\n".join(f"- [[{s}]]" for s in sorted(note_lists["app_sessions"], reverse=True)[:15]) or "- *(Save a session in Aprendiendo to populate)*"
    daily_progress_links = "\n".join(f"- [[{s}]]" for s in sorted(note_lists["daily_progress"], reverse=True)[:15]) or "- *(Auto-populated each day at rollover)*"
    vocab_links = "\n".join(f"- [[{s}]]" for s in sorted(note_lists["vocab"])) or "- *(None yet)*"

    dashboard_md = (
        "---\n"
        'title: "Aprendiendo — Spanish Knowledge Dashboard"\n'
        "type: dashboard\n"
        f"updated: {today}\n"
        "tags: [spanish, dashboard, moc]\n"
        "---\n\n"
        "# Aprendiendo — Spanish Learning Dashboard 🇪🇸\n\n"
        f"> Last synced from `gs://{bucket_name}` on `{today}` via `sync_obsidian.py`.\n\n"
        "## Core Profile\n"
        "- [[SKILLS]] — Cohesive B1+/B2 progress narrative, mastery matrix, and AI Tutor directives\n\n"
        "## Grammar Maps of Content\n"
        f"{grammar_links}\n\n"
        "## Live Wyzant Tutoring Recordings\n"
        f"{recording_links}\n\n"
        "## Recent Aprendiendo App Coaching Sessions\n"
        f"{app_session_links}\n\n"
        "## Daily Progress Rollups\n"
        f"{daily_progress_links}\n\n"
        "## Vocabulary Sheets & References\n"
        f"{vocab_links}\n\n"
        f"## Curriculum Worksheets\n"
        f"- **{counts['sessions']}** parsed curriculum notes in `vault/Lessons/Sessions/` (browse via Graph View or Backlinks from Grammar notes).\n"
    )
    (vault_dir / "00-Aprendiendo-Dashboard.md").write_text(dashboard_md, encoding="utf-8")

    return {"vault_dir": str(vault_dir), "counts": counts}


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync Aprendiendo GCS learnings into local Obsidian vault")
    parser.add_argument("--vault-dir", type=Path, default=DEFAULT_VAULT_DIR)
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument("--project", default=DEFAULT_PROJECT_ID)
    args = parser.parse_args()

    res = sync_vault(vault_dir=args.vault_dir, bucket_name=args.bucket, project_id=args.project)
    print(f"Synced Obsidian vault -> {res['vault_dir']}")
    for k, v in res["counts"].items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
