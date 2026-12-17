"""
Unified FSRS Spaced-Repetition Practice Engine for Aprendiendo.

Powers all interactive button-based practice modules:
- por_para             : Por vs. Para (2-choice)
- pronombres_relativos : Pronombres Relativos (que, lo que, quien, quienes, etc.)
- mandatos             : Mandatos Formales e Informales
- vocab                : Vocab Review (Vivienda, Tecnología, Automóvil, Meaning-changers)
- adverbios            : Adverbios (-mente, series rule, adverbial phrases)
- reflexivos           : Verbos Reflexivos (daily, reciprocal, accidental se)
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
from learning_optimizer import today_local_str

DATA_DIR = Path(__file__).parent.parent / "data"
GEN_MODEL = os.getenv("GEMINI_ACTIVITY_MODEL", "gemini-3.5-flash-lite")

PRACTICE_MODULES: dict[str, dict[str, Any]] = {
    "por_para": {
        "title": "Por vs. Para",
        "emoji": "⚖️",
        "description": "Duration vs. deadline, cause vs. goal, exchange vs. recipient, and minimal pairs.",
        "deck_file": "por_para_deck.json",
        "state_blob": "state/por_para_fsrs.json",
        "custom_blob": "state/por_para_custom_cards.json",
        "default_options": ["por", "para"],
        "obsidian_link": "[[Por-vs-Para]]",
        "tag": "por-vs-para",
        "gen_guidance": (
            "unambiguous B1+/B2 Spanish 'por' vs. 'para' fill-in-the-blank cards with options=['por', 'para']. "
            "Cover duration, deadline, cause, recipient, exchange, movement through, destination, and set expressions."
        ),
    },
    "pronombres_relativos": {
        "title": "Pronombres Relativos",
        "emoji": "🔗",
        "description": "que, lo que, quien, quienes, el que, donde, and cuyo in complex clauses.",
        "deck_file": "pronombres_relativos_deck.json",
        "state_blob": "state/practice_pronombres_relativos_fsrs.json",
        "custom_blob": "state/practice_pronombres_relativos_custom.json",
        "default_options": ["que", "lo que", "quien", "quienes"],
        "obsidian_link": "[[SKILLS]]",
        "tag": "pronombres-relativos",
        "gen_guidance": (
            "unambiguous B1+/B2 Spanish relative pronoun fill-in-the-blank cards with 4 distinct options "
            "(e.g., ['que', 'lo que', 'quien', 'quienes'] or ['el que', 'la que', 'lo que', 'donde']). "
            "Test people after prepositions (quien/quienes), abstract ideas (lo que), and non-restrictive clauses."
        ),
    },
    "mandatos": {
        "title": "Mandatos Formales e Informales",
        "emoji": "📣",
        "description": "Affirmative/negative tú, usted/ustedes commands, irregulars, and pronoun placement.",
        "deck_file": "mandatos_deck.json",
        "state_blob": "state/practice_mandatos_fsrs.json",
        "custom_blob": "state/practice_mandatos_custom.json",
        "default_options": None,
        "obsidian_link": "[[Commands-Mandatos]]",
        "tag": "mandatos",
        "gen_guidance": (
            "unambiguous B1+/B2 Spanish formal (usted/ustedes) and informal (tú affirmative/negative) command cards "
            "with 4 plausible verb-form options (e.g., testing opposite subjunctive endings, irregular tú commands "
            "ven/di/sal/haz/ten/ve/pon/sé, and reflexive/object pronoun placement like súbanse, levántese, dime)."
        ),
    },
    "vocab": {
        "title": "Vocab Review",
        "emoji": "📖",
        "description": "La Vivienda, La Tecnología, El Automóvil, and Preterite/Imperfect meaning-changers.",
        "deck_file": "vocab_deck.json",
        "state_blob": "state/practice_vocab_fsrs.json",
        "custom_blob": "state/practice_vocab_custom.json",
        "default_options": None,
        "obsidian_link": "[[SKILLS]]",
        "tag": "vocab-review",
        "gen_guidance": (
            "unambiguous B1+/B2 Spanish vocabulary-in-context fill-in-the-blank cards with 4 Spanish word/phrase options "
            "drawing from housing/chores (la vivienda), technology (la tecnología), cars/driving (el automóvil), "
            "and verbs that change meaning in preterite vs. imperfect (conocer, saber, querer, poder, tener)."
        ),
    },
    "adverbios": {
        "title": "Adverbios",
        "emoji": "⚡",
        "description": "-mente formation, accent retention, series rule, and adverbial phrases.",
        "deck_file": "adverbios_deck.json",
        "state_blob": "state/practice_adverbios_fsrs.json",
        "custom_blob": "state/practice_adverbios_custom.json",
        "default_options": None,
        "obsidian_link": "[[Adverbs]]",
        "tag": "adverbios",
        "gen_guidance": (
            "unambiguous B1+/B2 Spanish adverb fill-in-the-blank cards with 4 options testing -mente formation "
            "(feminine singular adjective + -mente with accent preservation like fácilmente/rápidamente), "
            "series rule (lenta y cuidadosamente), and phrases (a menudo, apenas, a tiempo, por lo menos, además)."
        ),
    },
    "reflexivos": {
        "title": "Verbos Reflexivos",
        "emoji": "🔄",
        "description": "Daily reflexives, reciprocal reflexives (nos/se), and accidental 'se' agreement.",
        "deck_file": "reflexivos_deck.json",
        "state_blob": "state/practice_reflexivos_fsrs.json",
        "custom_blob": "state/practice_reflexivos_custom.json",
        "default_options": None,
        "obsidian_link": "[[Se-Constructions]]",
        "tag": "verbos-reflexivos",
        "gen_guidance": (
            "unambiguous B1+/B2 Spanish reflexive verb cards with 4 options covering daily routine reflexives, "
            "reciprocal reflexives (nos ayudamos, se saludaron, se dan la mano), and accidental 'se' number agreement "
            "(se me perdió la llave vs. se me perdieron las llaves)."
        ),
    },
}


class PracticeEngine:
    """FSRS spaced-repetition engine for a specific Spanish practice module."""

    def __init__(
        self,
        module_id: str,
        bucket_name: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> None:
        if module_id not in PRACTICE_MODULES:
            raise KeyError(f"Unknown practice module: {module_id}")
        self.module_id = module_id
        self.meta = PRACTICE_MODULES[module_id]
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
            "daily_date": today_local_str(),
            "daily_answered": 0,
            "daily_correct": 0,
            "daily_streak": 0,
            "daily_missed": [],
            "recent_missed": [],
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

        seed_path = DATA_DIR / self.meta["deck_file"]
        if seed_path.exists():
            for c in json.loads(seed_path.read_text(encoding="utf-8")):
                if "options" not in c and self.meta.get("default_options"):
                    c["options"] = list(self.meta["default_options"])
                self._cards_by_id[c["id"]] = c

        bucket = self._get_bucket()
        if bucket is not None:
            try:
                custom_blob = bucket.blob(self.meta["custom_blob"])
                if custom_blob.exists(timeout=5):
                    for c in json.loads(custom_blob.download_as_text(encoding="utf-8", timeout=8)):
                        if "options" not in c and self.meta.get("default_options"):
                            c["options"] = list(self.meta["default_options"])
                        self._cards_by_id[c["id"]] = c
            except Exception:
                pass

            try:
                state_blob = bucket.blob(self.meta["state_blob"])
                if state_blob.exists(timeout=5):
                    loaded = json.loads(state_blob.download_as_text(encoding="utf-8", timeout=8))
                    self._state.update(loaded)
            except Exception:
                pass

        self._loaded = True
        self._rollover_if_new_day()

    def _rollover_if_new_day(self) -> Optional[str]:
        """If calendar day changed (America/New_York), offload yesterday's progress and reset daily counters."""
        today = today_local_str()
        prev_date = self._state.get("daily_date")
        if not prev_date:
            self._state["daily_date"] = today
            return None
        if prev_date == today:
            return None

        offloaded_path = None
        if self._state.get("daily_answered", 0) > 0:
            offloaded_path = self.offload_and_reset_daily(force_date=prev_date, new_date=today)
        else:
            self._state["daily_date"] = today
            self._state["daily_answered"] = 0
            self._state["daily_correct"] = 0
            self._state["daily_streak"] = 0
            self._state["daily_missed"] = []
            self._save_state()
        return offloaded_path

    def offload_and_reset_daily(
        self,
        force_date: Optional[str] = None,
        new_date: Optional[str] = None,
    ) -> Optional[str]:
        """Write daily practice progress to GCS `parsed/daily_progress/` and reset daily counters."""
        self._ensure_loaded()
        answered = self._state.get("daily_answered", 0)
        if answered <= 0:
            if new_date:
                self._state["daily_date"] = new_date
                self._save_state()
            return None

        date_str = force_date or self._state.get("daily_date") or today_local_str()
        correct = self._state.get("daily_correct", 0)
        pct = round((correct / answered) * 100) if answered else 0
        missed = self._state.get("daily_missed") or []

        missed_lines = [
            f"- **{m.get('full_sentence', '')}** *(chose `{m.get('choice')}`, correct `{m.get('answer')}` — {m.get('rule_label', '')})*"
            for m in missed
        ]
        missed_md = "\n".join(missed_lines) if missed_lines else "- *No mistakes recorded today!*"

        md = (
            "---\n"
            f'title: "Daily Progress — {self.meta["title"]} ({date_str})"\n'
            "type: daily-progress\n"
            f"date: {date_str}\n"
            f"activity_mode: {self.module_id}\n"
            f"answered: {answered}\n"
            f"correct: {correct}\n"
            f"accuracy_pct: {pct}\n"
            f"tags: [spanish, daily-progress, {self.meta['tag']}, fsrs]\n"
            "---\n\n"
            f"# Daily Progress: {self.meta['title']} — {date_str}\n\n"
            f"- **Score:** `{correct}/{answered}` (`{pct}%`)\n"
            f"- **Related:** [[00-Aprendiendo-Dashboard]], [[SKILLS]], {self.meta['obsidian_link']}\n\n"
            "## Missed Items to Reinforce\n\n"
            f"{missed_md}\n"
        )

        gcs_path = f"parsed/daily_progress/{date_str}_{self.module_id}.md"
        bucket = self._get_bucket()
        if bucket is not None:
            bucket.blob(gcs_path).upload_from_string(
                md, content_type="text/markdown; charset=utf-8"
            )

        # Reset daily counters while preserving lifetime FSRS memory schedules
        self._state["daily_date"] = new_date or today_local_str()
        self._state["daily_answered"] = 0
        self._state["daily_correct"] = 0
        self._state["daily_streak"] = 0
        self._state["daily_missed"] = []
        self._save_state()
        return gcs_path

    def _save_state(self) -> None:
        bucket = self._get_bucket()
        if bucket is None:
            return
        try:
            bucket.blob(self.meta["state_blob"]).upload_from_string(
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
            blob = bucket.blob(self.meta["custom_blob"])
            existing = json.loads(blob.download_as_text(encoding="utf-8")) if blob.exists() else []
            existing.extend(new_cards)
            blob.upload_from_string(
                json.dumps(existing, indent=2, ensure_ascii=False),
                content_type="application/json",
            )
        except Exception:
            pass

    def get_stats_summary(self) -> dict[str, Any]:
        self._ensure_loaded()
        self._rollover_if_new_day()
        total = self._state.get("total_answered", 0)
        correct = self._state.get("total_correct", 0)
        accuracy = round((correct / total) * 100) if total else 0

        d_total = self._state.get("daily_answered", 0)
        d_correct = self._state.get("daily_correct", 0)
        d_accuracy = round((d_correct / d_total) * 100) if d_total else 0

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
                    if Card.from_dict(fsrs_cards[cid]).due <= now:
                        due_count += 1
                except Exception:
                    due_count += 1

        return {
            "module_id": self.module_id,
            "title": self.meta["title"],
            "emoji": self.meta["emoji"],
            "daily_date": self._state.get("daily_date", today_local_str()),
            "daily_answered": d_total,
            "daily_correct": d_correct,
            "daily_accuracy_pct": d_accuracy,
            "daily_streak": self._state.get("daily_streak", 0),
            "total_answered": total,
            "total_correct": correct,
            "accuracy_pct": accuracy,
            "streak": self._state.get("daily_streak", 0),
            "deck_size": len(self._cards_by_id),
            "due_count": due_count,
            "weakest_rules": [
                {"rule": r, "accuracy_pct": round(acc * 100), "seen": seen}
                for acc, r, seen in weak_rules[:3]
            ],
        }

    def get_next_card(self, exclude_id: Optional[str] = None) -> dict[str, Any]:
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
        options = card.get("options") or self.meta.get("default_options") or []
        return {
            "module_id": self.module_id,
            "title": self.meta["title"],
            "card": {
                "id": card["id"],
                "sentence_before": card["sentence_before"],
                "sentence_after": card["sentence_after"],
                "options": options,
                "english_hint": card.get("english_hint", ""),
                "rule_category": card.get("rule_category", ""),
            },
            "stats": self.get_stats_summary(),
        }

    def submit_answer(self, card_id: str, choice: str) -> dict[str, Any]:
        self._ensure_loaded()
        self._rollover_if_new_day()
        if card_id not in self._cards_by_id:
            raise KeyError(f"Unknown card_id: {card_id}")

        card = self._cards_by_id[card_id]
        choice_norm = (choice or "").strip()
        answer_str = (card["answer"] or "").strip()
        correct = choice_norm.lower() == answer_str.lower()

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

        before = card["sentence_before"]
        needs_cap = not before.strip() or before.strip().endswith(("¡", "¿", ".", "!", "?"))
        ans_display = answer_str[0].upper() + answer_str[1:] if needs_cap and answer_str else answer_str
        full_sentence = f"{before}{ans_display}{card['sentence_after']}"

        self._state["total_answered"] = self._state.get("total_answered", 0) + 1
        self._state["daily_answered"] = self._state.get("daily_answered", 0) + 1
        if correct:
            self._state["total_correct"] = self._state.get("total_correct", 0) + 1
            self._state["daily_correct"] = self._state.get("daily_correct", 0) + 1
            self._state["streak"] = self._state.get("streak", 0) + 1
            self._state["daily_streak"] = self._state.get("daily_streak", 0) + 1
        else:
            self._state["streak"] = 0
            self._state["daily_streak"] = 0
            miss_record = {
                "card_id": card_id,
                "full_sentence": full_sentence,
                "choice": choice_norm,
                "answer": answer_str,
                "rule_label": card.get("rule_label", ""),
                "rule_category": card.get("rule_category", "general"),
            }
            self._state.setdefault("daily_missed", []).append(miss_record)
            recent = self._state.setdefault("recent_missed", [])
            recent.append(miss_record)
            if len(recent) > 15:
                del recent[:-15]

        rule_cat = card.get("rule_category", "general")
        r_stats = self._state.setdefault("rule_stats", {}).setdefault(
            rule_cat, {"correct": 0, "total": 0}
        )
        r_stats["total"] += 1
        if correct:
            r_stats["correct"] += 1

        self._save_state()

        return {
            "correct": correct,
            "choice": choice_norm,
            "answer": answer_str,
            "rule_category": rule_cat,
            "rule_label": card.get("rule_label", rule_cat),
            "explanation": card.get("explanation", ""),
            "english_hint": card.get("english_hint", ""),
            "full_sentence": full_sentence,
            "next_due": updated_card.due.isoformat(),
            "stats": self.get_stats_summary(),
        }

    def generate_adaptive_cards(
        self,
        genai_client: genai.Client,
        count: int = 5,
        location: str = "San Diego, CA",
    ) -> dict[str, Any]:
        self._ensure_loaded()
        stats = self.get_stats_summary()
        weak = [w["rule"] for w in stats.get("weakest_rules", [])]
        focus_str = ", ".join(weak) if weak else "core B1+/B2 rules for this topic"
        recent_missed = self._state.get("recent_missed") or []
        missed_context = ""
        if recent_missed:
            examples = "; ".join(
                f"{m.get('full_sentence')} (missed: chose {m.get('choice')})"
                for m in recent_missed[-4:]
            )
            missed_context = f" The learner recently missed these patterns—design fresh parallel drills reinforcing them: {examples}."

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
                            "options": {"type": "array", "items": {"type": "string"}},
                            "answer": {"type": "string"},
                            "rule_category": {"type": "string"},
                            "rule_label": {"type": "string"},
                            "english_hint": {"type": "string"},
                            "explanation": {"type": "string"},
                        },
                        "required": [
                            "sentence_before",
                            "sentence_after",
                            "options",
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
            f"Generate {count} brand-new, 100% unambiguous {self.meta['gen_guidance']} "
            f"Tailor themes for a learner in {location} (travel, Mexico, tech, cars, housing, daily life, golf). "
            f"Prioritize these rule categories: {focus_str}.{missed_context} "
            "Ensure `answer` matches one element in `options` verbatim, and sentence_before + answer + sentence_after "
            "forms a natural, properly spaced Spanish sentence."
        )

        interaction = genai_client.interactions.create(
            model=GEN_MODEL,
            system_instruction="You are an expert Spanish grammar author generating unambiguous multiple-choice exercises.",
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

        parsed = json.loads((interaction.output_text or "").strip())
        new_cards: list[dict[str, Any]] = []
        for item in parsed.get("cards", []):
            opts = [str(o).strip() for o in item.get("options", []) if str(o).strip()]
            ans = str(item.get("answer", "")).strip()
            if not opts or ans.lower() not in [o.lower() for o in opts]:
                continue
            cid = f"{self.module_id}_gen_{uuid.uuid4().hex[:8]}"
            card_obj = {
                "id": cid,
                "sentence_before": item["sentence_before"],
                "sentence_after": item["sentence_after"],
                "options": opts[:4],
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
            "module_id": self.module_id,
            "generated_count": len(new_cards),
            "deck_size": len(self._cards_by_id),
            "first_card": new_cards[0] if new_cards else None,
        }

    def save_round_log(self, round_items: list[dict[str, Any]]) -> dict[str, Any]:
        self._ensure_loaded()
        if not round_items:
            return {"status": "empty", "message": "Answer at least one card before saving."}

        now = datetime.now(timezone.utc)
        date_str = now.strftime("%Y-%m-%d")
        short_id = uuid.uuid4().hex[:6]
        total = len(round_items)
        correct = sum(1 for x in round_items if x.get("correct"))
        pct = round((correct / total) * 100)

        missed_lines = [
            f"- **{x.get('full_sentence', '')}** *(chose `{x.get('choice')}`, correct: `{x.get('answer')}` — {x.get('rule_label', '')})*"
            for x in round_items
            if not x.get("correct")
        ]
        missed_md = "\n".join(missed_lines) if missed_lines else "- *Perfect round — no mistakes!*"

        md = (
            "---\n"
            f'title: "{self.meta["title"]} Drill {date_str} ({correct}/{total})"\n'
            "type: app-session\n"
            f"date: {date_str}\n"
            f"activity_mode: {self.module_id}\n"
            f"score: {pct}\n"
            f"tags: [spanish, app-session, {self.meta['tag']}, fsrs]\n"
            "---\n\n"
            f"# {self.meta['title']} Drill — {date_str} (`{correct}/{total}` · `{pct}%`)\n\n"
            f"- **Related:** [[00-Aprendiendo-Dashboard]], [[SKILLS]], {self.meta['obsidian_link']}\n\n"
            "## Missed Items & Rules to Reinforce\n\n"
            f"{missed_md}\n"
        )

        gcs_path = f"parsed/app_sessions/{date_str}_{self.module_id}_{short_id}.md"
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


class PracticeRegistry:
    """Lazy registry of PracticeEngine instances for all modules."""

    def __init__(self, bucket_name: Optional[str] = None, project_id: Optional[str] = None) -> None:
        self.bucket_name = bucket_name
        self.project_id = project_id
        self._engines: dict[str, PracticeEngine] = {}

    def get(self, module_id: str) -> PracticeEngine:
        if module_id not in self._engines:
            self._engines[module_id] = PracticeEngine(
                module_id=module_id,
                bucket_name=self.bucket_name,
                project_id=self.project_id,
            )
        return self._engines[module_id]

    def list_modules(self) -> list[dict[str, Any]]:
        return [
            {
                "id": mid,
                "title": m["title"],
                "emoji": m["emoji"],
                "description": m["description"],
            }
            for mid, m in PRACTICE_MODULES.items()
        ]
