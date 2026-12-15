"""
Por vs. Para Interactive Activity Engine with FSRS Spaced Repetition.

Combines:
- Curated 40-card B1+/B2 seed deck (`data/por_para_deck.json`) grounded in Matt's Wyzant units
- `py-fsrs` (open-spaced-repetition) scheduling persisted in GCS (`state/por_para_fsrs.json`)
- Adaptive Gemini Interactions API card generation (JSON `response_format`) targeting weak rules
- Obsidian-ready round logging (`parsed/app_sessions/`) tagged with [[Por-vs-Para]]
"""

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fsrs import Card, Rating, Scheduler
from google import genai
from google.cloud import storage

from ingest_lessons import DEFAULT_BUCKET, DEFAULT_PROJECT_ID

SEED_DECK_PATH = Path(__file__).parent.parent / "data" / "por_para_deck.json"
FSRS_STATE_BLOB = "state/por_para_fsrs.json"
CUSTOM_CARDS_BLOB = "state/por_para_custom_cards.json"
GEN_MODEL = os.getenv("GEMINI_ACTIVITY_MODEL", "gemini-3.5-flash-lite")


class PorParaEngine:
    """Manages FSRS spaced-repetition state, grading, and adaptive card generation for Por vs. Para."""

    def __init__(
        self,
        bucket_name: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> None:
        self.bucket_name = bucket_name or os.getenv("GCS_LESSONS_BUCKET", DEFAULT_BUCKET)
        self.project_id = project_id or os.getenv("GCP_PROJECT_ID", DEFAULT_PROJECT_ID)
        self.scheduler = Scheduler()
        self._cards_by_id: dict[str, dict[str, Any]] = {}
        self._state: dict[str, Any] = {
            "fsrs_cards": {},
            "rule_stats": {},
            "total_answered": 0,
            "total_correct": 0,
            "streak": 0,
        }
        self._loaded = False

    def _get_bucket(self) -> Optional[storage.Bucket]:
        try:
            client = storage.Client(
                project=self.project_id,
                client_options={"quota_project_id": self.project_id},
            )
            return client.bucket(self.bucket_name)
        except Exception:
            return None

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return

        # 1. Load curated seed deck
        if SEED_DECK_PATH.exists():
            seed_cards = json.loads(SEED_DECK_PATH.read_text(encoding="utf-8"))
            for c in seed_cards:
                self._cards_by_id[c["id"]] = c

        # 2. Load custom Gemini-generated cards & FSRS state from GCS
        bucket = self._get_bucket()
        if bucket is not None:
            try:
                custom_blob = bucket.blob(CUSTOM_CARDS_BLOB)
                if custom_blob.exists():
                    for c in json.loads(custom_blob.download_as_text(encoding="utf-8")):
                        self._cards_by_id[c["id"]] = c
            except Exception:
                pass

            try:
                state_blob = bucket.blob(FSRS_STATE_BLOB)
                if state_blob.exists():
                    loaded_state = json.loads(state_blob.download_as_text(encoding="utf-8"))
                    self._state.update(loaded_state)
            except Exception:
                pass

        self._loaded = True

    def _save_state(self) -> None:
        bucket = self._get_bucket()
        if bucket is None:
            return
        try:
            bucket.blob(FSRS_STATE_BLOB).upload_from_string(
                json.dumps(self._state, indent=2),
                content_type="application/json",
            )
        except Exception:
            pass

    def _save_custom_cards(self, new_cards: list[dict[str, Any]]) -> None:
        bucket = self._get_bucket()
        if bucket is None:
            return
        try:
            blob = bucket.blob(CUSTOM_CARDS_BLOB)
            existing = json.loads(blob.download_as_text(encoding="utf-8")) if blob.exists() else []
            existing.extend(new_cards)
            blob.upload_from_string(
                json.dumps(existing, indent=2, ensure_ascii=False),
                content_type="application/json",
            )
        except Exception:
            pass

    def _get_stats_summary(self) -> dict[str, Any]:
        total = self._state.get("total_answered", 0)
        correct = self._state.get("total_correct", 0)
        accuracy = round((correct / total) * 100) if total else 0

        rule_stats: dict[str, dict[str, int]] = self._state.get("rule_stats", {})
        weak_rules: list[tuple[float, str, int]] = []
        for rule, counts in rule_stats.items():
            seen = counts.get("total", 0)
            ok = counts.get("correct", 0)
            if seen > 0:
                weak_rules.append((ok / seen, rule, seen))
        weak_rules.sort(key=lambda x: (x[0], -x[2]))

        now = datetime.now(timezone.utc)
        due_count = 0
        fsrs_cards = self._state.get("fsrs_cards", {})
        for cid in self._cards_by_id:
            if cid not in fsrs_cards:
                due_count += 1
            else:
                try:
                    c_obj = Card.from_dict(fsrs_cards[cid])
                    if c_obj.due <= now:
                        due_count += 1
                except Exception:
                    due_count += 1

        return {
            "total_answered": total,
            "total_correct": correct,
            "accuracy_pct": accuracy,
            "streak": self._state.get("streak", 0),
            "deck_size": len(self._cards_by_id),
            "due_count": due_count,
            "weakest_rules": [
                {"rule": r, "accuracy_pct": round(acc * 100), "seen": seen}
                for acc, r, seen in weak_rules[:3]
            ],
        }

    def get_next_card(self, exclude_id: Optional[str] = None) -> dict[str, Any]:
        """Select the highest-priority due FSRS card (overdue missed -> unseen -> earliest due)."""
        self._ensure_loaded()
        now = datetime.now(timezone.utc)
        fsrs_cards = self._state.get("fsrs_cards", {})

        overdue: list[tuple[datetime, str]] = []
        unseen: list[str] = []
        upcoming: list[tuple[datetime, str]] = []

        for cid in sorted(self._cards_by_id.keys()):
            if cid == exclude_id and len(self._cards_by_id) > 1:
                continue
            if cid not in fsrs_cards:
                unseen.append(cid)
            else:
                try:
                    c_obj = Card.from_dict(fsrs_cards[cid])
                    if c_obj.due <= now:
                        overdue.append((c_obj.due, cid))
                    else:
                        upcoming.append((c_obj.due, cid))
                except Exception:
                    unseen.append(cid)

        if overdue:
            overdue.sort(key=lambda x: x[0])
            chosen_id = overdue[0][1]
        elif unseen:
            chosen_id = unseen[0]
        elif upcoming:
            upcoming.sort(key=lambda x: x[0])
            chosen_id = upcoming[0][1]
        else:
            chosen_id = next(iter(self._cards_by_id.keys()))

        card = self._cards_by_id[chosen_id]
        return {
            "card": {
                "id": card["id"],
                "sentence_before": card["sentence_before"],
                "sentence_after": card["sentence_after"],
                "english_hint": card.get("english_hint", ""),
                "rule_category": card.get("rule_category", ""),
            },
            "stats": self._get_stats_summary(),
        }

    def submit_answer(self, card_id: str, choice: str) -> dict[str, Any]:
        """Grade user choice ('por' or 'para'), update FSRS card schedule, and persist to GCS."""
        self._ensure_loaded()
        choice_norm = (choice or "").strip().lower()
        if choice_norm not in ("por", "para"):
            raise ValueError("Choice must be 'por' or 'para'.")
        if card_id not in self._cards_by_id:
            raise KeyError(f"Unknown card_id: {card_id}")

        card = self._cards_by_id[card_id]
        correct = choice_norm == card["answer"].lower()

        # Update FSRS card schedule
        fsrs_cards = self._state.setdefault("fsrs_cards", {})
        if card_id in fsrs_cards:
            try:
                fsrs_card = Card.from_dict(fsrs_cards[card_id])
            except Exception:
                fsrs_card = Card()
        else:
            fsrs_card = Card()

        rating = Rating.Good if correct else Rating.Again
        updated_card, _ = self.scheduler.review_card(fsrs_card, rating)
        fsrs_cards[card_id] = updated_card.to_dict()

        # Update aggregate & per-rule stats
        self._state["total_answered"] = self._state.get("total_answered", 0) + 1
        if correct:
            self._state["total_correct"] = self._state.get("total_correct", 0) + 1
            self._state["streak"] = self._state.get("streak", 0) + 1
        else:
            self._state["streak"] = 0

        rule_cat = card.get("rule_category", "general")
        r_stats = self._state.setdefault("rule_stats", {}).setdefault(
            rule_cat, {"correct": 0, "total": 0}
        )
        r_stats["total"] += 1
        if correct:
            r_stats["correct"] += 1

        self._save_state()

        # Build natural full sentence (capitalize if blank is at sentence start)
        before = card["sentence_before"]
        ans_display = card["answer"].capitalize() if not before.strip() or before.strip().endswith("¡") or before.strip().endswith("¿") else card["answer"]
        full_sentence = f"{before}{ans_display}{card['sentence_after']}"

        return {
            "correct": correct,
            "choice": choice_norm,
            "answer": card["answer"],
            "rule_category": rule_cat,
            "rule_label": card.get("rule_label", rule_cat),
            "explanation": card.get("explanation", ""),
            "english_hint": card.get("english_hint", ""),
            "full_sentence": full_sentence,
            "next_due": updated_card.due.isoformat(),
            "stats": self._get_stats_summary(),
        }

    def generate_adaptive_cards(
        self,
        genai_client: genai.Client,
        count: int = 5,
        location: str = "San Diego, CA",
    ) -> dict[str, Any]:
        """Generate fresh, unambiguous Por vs. Para cards targeting Matt's weakest rules."""
        self._ensure_loaded()
        stats = self._get_stats_summary()
        weak = [w["rule"] for w in stats.get("weakest_rules", [])]
        focus_str = (
            ", ".join(weak)
            if weak
            else "por_duration, para_deadline, por_cause_motive, para_recipient, por_exchange_substitution"
        )

        schema = {
            "type": "object",
            "properties": {
                "cards": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "sentence_before": {"type": "string"},
                            "sentence_after": {"type": "string"},
                            "answer": {"type": "string", "enum": ["por", "para"]},
                            "rule_category": {"type": "string"},
                            "rule_label": {"type": "string"},
                            "english_hint": {"type": "string"},
                            "explanation": {"type": "string"},
                        },
                        "required": [
                            "sentence_before",
                            "sentence_after",
                            "answer",
                            "rule_category",
                            "rule_label",
                            "english_hint",
                            "explanation",
                        ],
                    },
                }
            },
            "required": ["cards"],
        }

        prompt = (
            f"Generate {count} brand-new, 100% unambiguous B1+/B2 Spanish 'por' vs. 'para' fill-in-the-blank cards "
            f"for a learner in {location} (themes: travel, Mexico, technology, cars, housing, daily life, golf). "
            f"Prioritize these rule categories: {focus_str}. "
            "Each sentence must have ONLY ONE grammatically valid answer ('por' OR 'para', never ambiguous). "
            "Ensure sentence_before ends with a space (unless empty) and sentence_after starts with a space "
            "so sentence_before + answer + sentence_after reads cleanly."
        )

        interaction = genai_client.interactions.create(
            model=GEN_MODEL,
            system_instruction="You are an expert Spanish grammar author generating unambiguous Por vs. Para exercises.",
            input=prompt,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": schema,
            },
            generation_config={"thinking_level": "low"},
            store=False,
            timeout=60.0,
        )

        raw = (interaction.output_text or "").strip()
        parsed = json.loads(raw)
        new_cards: list[dict[str, Any]] = []
        for item in parsed.get("cards", []):
            ans = item.get("answer", "").strip().lower()
            if ans not in ("por", "para"):
                continue
            cid = f"pp_gen_{uuid.uuid4().hex[:8]}"
            card_obj = {
                "id": cid,
                "sentence_before": item["sentence_before"],
                "sentence_after": item["sentence_after"],
                "answer": ans,
                "rule_category": re.sub(r"[^a-z0-9_]+", "_", item["rule_category"].lower()).strip("_"),
                "rule_label": item["rule_label"],
                "english_hint": item["english_hint"],
                "explanation": item["explanation"],
            }
            self._cards_by_id[cid] = card_obj
            new_cards.append(card_obj)

        if new_cards:
            self._save_custom_cards(new_cards)

        return {
            "generated_count": len(new_cards),
            "deck_size": len(self._cards_by_id),
            "first_card": new_cards[0] if new_cards else None,
        }

    def save_round_log(self, round_items: list[dict[str, Any]]) -> dict[str, Any]:
        """Persist a completed Por vs. Para practice round to GCS for Obsidian & SKILLS.md."""
        self._ensure_loaded()
        if not round_items:
            return {"status": "empty", "message": "Answer at least one card before saving."}

        now = datetime.now(timezone.utc)
        date_str = now.strftime("%Y-%m-%d")
        short_id = uuid.uuid4().hex[:6]
        total = len(round_items)
        correct = sum(1 for x in round_items if x.get("correct"))
        pct = round((correct / total) * 100)

        missed_lines = []
        for x in round_items:
            if not x.get("correct"):
                missed_lines.append(
                    f"- **{x.get('full_sentence', '')}** *(chose `{x.get('choice')}`, correct: `{x.get('answer')}` — {x.get('rule_label', '')})*"
                )

        missed_md = "\n".join(missed_lines) if missed_lines else "- *Perfect round — no mistakes!*"
        md = (
            "---\n"
            f'title: "Por vs. Para Drill {date_str} ({correct}/{total})"\n'
            "type: app-session\n"
            f"date: {date_str}\n"
            "activity_mode: por_vs_para\n"
            f"score: {pct}\n"
            "tags: [spanish, app-session, por-vs-para, fsrs]\n"
            "---\n\n"
            f"# Por vs. Para Drill — {date_str} (`{correct}/{total}` · `{pct}%`)\n\n"
            "- **Related:** [[00-Aprendiendo-Dashboard]], [[SKILLS]], [[Por-vs-Para]]\n\n"
            "## Missed Items & Rules to Reinforce\n\n"
            f"{missed_md}\n"
        )

        gcs_path = f"parsed/app_sessions/{date_str}_por_vs_para_{short_id}.md"
        bucket = self._get_bucket()
        if bucket is not None:
            bucket.blob(gcs_path).upload_from_string(
                md, content_type="text/markdown; charset=utf-8"
            )
            return {
                "status": "saved",
                "gcs_path": gcs_path,
                "gcs_uri": f"gs://{self.bucket_name}/{gcs_path}",
                "score": f"{correct}/{total} ({pct}%)",
            }
        return {"status": "local_only", "score": f"{correct}/{total} ({pct}%)"}
