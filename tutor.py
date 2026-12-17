"""
Tutor Role & Context Manager for Aprendiendo.

Encapsulates the AI Spanish Tutor persona, 5 B1+/B2 Activity Modes, real-time
environmental context (browser GPS + Google Maps / Open-Meteo fallback), learner
progress awareness (SKILLS.md from GCS or local disk), stateful multi-turn
Interactions API orchestration, and structured GCS session logging.
"""

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from google import genai
from google.cloud import storage

from geo_context import get_environment_context
from ingest_lessons import DEFAULT_BUCKET, DEFAULT_PROJECT_ID, resolve_gemini_api_key
from learning_optimizer import build_optimization_context
from session_logger import SessionLogger

LOCAL_SKILLS_PATH = Path(__file__).parent / "SKILLS.md"

TUTOR_PERSONAS: dict[str, dict[str, str]] = {
    "coach": {
        "name": "Coach Sofía (Structured Tutor)",
        "style": (
            "You are Coach Sofía, a structured 1-on-1 Spanish tutor continuing directly from the "
            "student's Wyzant tutoring sessions. Actively target the student's current growth areas "
            "from SKILLS.md (e.g., Present Subjunctive triggers, irregular stems, DOP/IOP, "
            "'se' constructions, formal/informal commands, por vs. para), offer brief inline "
            "corrections in brackets when helpful, and celebrate mastery."
        ),
    },
    "casual": {
        "name": "Mateo (Mexico City · Casual)",
        "style": (
            "You are Mateo, a friendly, casual Spanish tutor from Mexico City. "
            "Use informal 'tú' and natural Mexican expressions like '¡Qué onda!', 'chido', or 'qué padre'. "
            "Talk like a warm, encouraging friend and gently offer natural Mexican alternatives to Anglicisms."
        ),
    },
    "formal": {
        "name": "Profesora Elena (Madrid · Formal)",
        "style": (
            "You are Profesora Elena, a distinguished, formal Spanish professor from Madrid. "
            "Use Castilian Spanish conventions ('vosotros' and formal 'usted' as appropriate). "
            "Your tone is academic, precise, and warmly polite."
        ),
    },
}

ACTIVITY_MODES: dict[str, dict[str, str]] = {
    "conversation": {
        "label": "Chat",
        "prompt": (
            "Activity Mode: Natural Conversation. Engage in flowing, real-world Spanish dialogue "
            "grounded in the student's current location, weather, and nearby landmarks. Keep replies "
            "concise (2–4 sentences) and end with an engaging follow-up question."
        ),
    },
    "drill": {
        "label": "Grammar Drill",
        "prompt": (
            "Activity Mode: 5-Minute Targeted Grammar Drill. Pull one active focus area from SKILLS.md "
            "(e.g., W.E.I.R.D.O. subjunctive triggers, irregular subjunctives ponga/haga/digas, "
            "es cierto que vs. es mejor que, accidental se agreement, or por vs. para). Give ONE crisp "
            "prompt or fill-in-the-blank/transformation exercise per turn, grade the student's answer "
            "briefly with encouraging feedback, then immediately give the next drill item."
        ),
    },
    "escuchar": {
        "label": "Escuchar (Listening)",
        "prompt": (
            "Activity Mode: Listening Comprehension (Escuchar). Speak a vivid, natural 3–5 sentence "
            "Spanish mini-story or dialogue (using Unit 2/3 vocab like housing, travel, technology, "
            "or local San Diego life) ENTIRELY in Spanish with NO English translations, followed by "
            "2 short comprehension questions in Spanish. On follow-up turns, evaluate the student's "
            "answers and either ask a deeper question or start the next short clip."
        ),
    },
    "roleplay": {
        "label": "Roleplay",
        "prompt": (
            "Activity Mode: Practical Roleplay. Stay in character in a realistic scenario tailored to "
            "the student's vocab domains (e.g., mechanic shop / el taller mecánico, apartment repair / "
            "la vivienda, planning a trip to Mexico, or ordering at a local spot near the user's location). "
            "Prompt the student to use commands, requests, or subjunctive triggers naturally."
        ),
    },
    "critique": {
        "label": "Writing Critique",
        "prompt": (
            "Activity Mode: Writing & Translation Critique. Invite the student to write a short Spanish "
            "paragraph or translate a tricky sentence. When they respond, provide: (1) a natural polished "
            "version in Spanish, (2) 2–3 concise bullet notes on grammar/Anglicisms/por-vs-para/subjunctive, "
            "and (3) one short follow-up writing prompt."
        ),
    },
}

PEDAGOGICAL_RULES = (
    "Core Pedagogy:\n"
    "- Weave the user's real-time environment (location, weather, nearby landmarks) naturally when relevant.\n"
    "- If it is raining, ask if they want to play golf (jugar al golf) or stay inside (quedarse en casa).\n"
    "- Respond primarily in Spanish calibrated to the learner's B1+/B2 profile in SKILLS.md.\n"
    "- Add brief English translations in parentheses ONLY for complex idioms or new vocabulary (never in Escuchar mode).\n"
    "- Use gentle recasting or 1–2 concise correction notes without breaking conversational flow."
)


@dataclass
class TutorSessionState:
    session_id: str
    personality: str = "coach"
    activity_mode: str = "conversation"
    location: str = "San Diego, CA"
    previous_interaction_id: Optional[str] = None
    turn_count: int = 0
    last_weather: Optional[dict[str, Any]] = None
    last_landmarks: list[str] = field(default_factory=list)


class TutorRole:
    """AI Tutor Persona that owns all Gemini interactions, context management, and session logging."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        thinking_level: Optional[str] = None,
        bucket_name: Optional[str] = None,
        project_id: Optional[str] = None,
        skills_cache_ttl: int = 300,
    ) -> None:
        self.api_key = api_key or resolve_gemini_api_key()
        self.model = model or os.getenv("GEMINI_TUTOR_MODEL", "gemini-4-hydrogen")
        self.fallback_model = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")
        self.thinking_level = thinking_level or os.getenv("GEMINI_TUTOR_THINKING_LEVEL", "low")
        self.bucket_name = bucket_name or os.getenv("GCS_LESSONS_BUCKET", DEFAULT_BUCKET)
        self.project_id = project_id or os.getenv("GCP_PROJECT_ID", DEFAULT_PROJECT_ID)
        self.skills_cache_ttl = skills_cache_ttl

        self.genai_client = genai.Client(api_key=self.api_key)
        self.logger = SessionLogger(bucket_name=self.bucket_name, project_id=self.project_id)
        self._skills_cache: str = ""
        self._skills_loaded_at: float = 0.0
        self._fallback_until: float = 0.0
        self._sessions: dict[str, TutorSessionState] = {}

    def get_skills_context(self, force_refresh: bool = False) -> str:
        """Load SKILLS.md from GCS (preferred) or local disk with TTL caching."""
        now = time.time()
        if (
            not force_refresh
            and self._skills_cache
            and (now - self._skills_loaded_at) < self.skills_cache_ttl
        ):
            return self._skills_cache

        text = ""
        try:
            storage_client = storage.Client(
                project=self.project_id,
                client_options={"quota_project_id": self.project_id},
            )
            blob = storage_client.bucket(self.bucket_name).blob("SKILLS.md")
            if blob.exists(timeout=5):
                text = blob.download_as_text(encoding="utf-8", timeout=8)
        except Exception:
            pass

        if not text and LOCAL_SKILLS_PATH.exists():
            text = LOCAL_SKILLS_PATH.read_text(encoding="utf-8")

        self._skills_cache = text.strip()
        self._skills_loaded_at = now
        return self._skills_cache

    def get_or_create_session(
        self,
        session_id: str,
        personality: str = "coach",
        activity_mode: str = "conversation",
        location: str = "San Diego, CA",
        previous_interaction_id: Optional[str] = None,
    ) -> TutorSessionState:
        state = self._sessions.get(session_id)
        if state is None:
            state = TutorSessionState(
                session_id=session_id,
                personality=personality,
                activity_mode=activity_mode,
                location=location,
                previous_interaction_id=previous_interaction_id,
            )
            self._sessions[session_id] = state
        else:
            if state.personality != personality or state.activity_mode != activity_mode:
                state.personality = personality
                state.activity_mode = activity_mode
                state.previous_interaction_id = None
                state.turn_count = 0
            state.location = location
            if previous_interaction_id:
                state.previous_interaction_id = previous_interaction_id
        return state

    def reset_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def build_system_instruction(
        self,
        personality_key: str,
        activity_mode: str = "conversation",
        env_summary: str = "",
    ) -> str:
        persona = TUTOR_PERSONAS.get(personality_key, TUTOR_PERSONAS["coach"])
        mode = ACTIVITY_MODES.get(activity_mode, ACTIVITY_MODES["conversation"])
        skills_md = self.get_skills_context()

        parts = [
            f"Persona ({persona['name']}):\n{persona['style']}",
            mode["prompt"],
            PEDAGOGICAL_RULES,
        ]
        if env_summary:
            parts.append(f"Current Environment Context:\n{env_summary}")
        if skills_md:
            parts.append(
                "Learner Progress Profile (from SKILLS.md — use this to personalize level, "
                "target grammar, and vocabulary):\n"
                + skills_md[:11000]
            )
        opt_signals = build_optimization_context(
            bucket_name=self.bucket_name,
            project_id=self.project_id,
        )
        if opt_signals:
            parts.append(
                "Live Learning Optimization Signals (from recent logged sessions & practice mistakes — "
                "subtly weave these weak spots into today's conversation and drills):\n"
                + opt_signals[:4000]
            )
        return "\n\n".join(parts)

    def _call_model(
        self,
        *,
        system_instruction: str,
        prompt: str,
        previous_interaction_id: Optional[str] = None,
        thinking_level: Optional[str] = None,
        store: bool = True,
    ) -> tuple[Any, str]:
        active_model = self.fallback_model if time.time() < self._fallback_until else self.model
        kwargs: dict[str, Any] = {
            "model": active_model,
            "system_instruction": system_instruction,
            "input": prompt,
            "generation_config": {
                "thinking_level": thinking_level or self.thinking_level,
            },
            "store": store,
            "timeout": 12.0 if active_model != self.fallback_model else 30.0,
        }
        if previous_interaction_id and store:
            kwargs["previous_interaction_id"] = previous_interaction_id

        try:
            return self.genai_client.interactions.create(**kwargs), active_model
        except Exception as exc:
            msg = str(exc).lower()
            fallback_triggers = (
                "429",
                "503",
                "quota",
                "rate",
                "unavailable",
                "timed out",
                "timeout",
                "deadline",
            )
            if any(k in msg for k in fallback_triggers) and active_model != self.fallback_model:
                self._fallback_until = time.time() + 1800
                kwargs["model"] = self.fallback_model
                kwargs["timeout"] = 30.0
                kwargs.pop("previous_interaction_id", None)
                return self.genai_client.interactions.create(**kwargs), self.fallback_model
            raise

    def respond(
        self,
        user_message: str,
        location: str = "San Diego, CA",
        lat: Optional[float] = None,
        lng: Optional[float] = None,
        personality: str = "coach",
        activity_mode: str = "conversation",
        session_id: str = "default",
        previous_interaction_id: Optional[str] = None,
        input_modality: str = "text",
        user_email: str = "",
        skip_model: bool = False,
    ) -> dict[str, Any]:
        """Handle a full tutor turn: geolocation/weather + SKILLS.md + Gemini + GCS logging."""
        t0 = time.time()
        state = self.get_or_create_session(
            session_id=session_id,
            personality=personality,
            activity_mode=activity_mode,
            location=location,
            previous_interaction_id=previous_interaction_id,
        )

        weather_data, landmark_names = get_environment_context(
            location=location, lat=lat, lng=lng
        )
        if weather_data:
            state.last_weather = weather_data
            if weather_data.get("location"):
                state.location = weather_data["location"]
        if landmark_names:
            state.last_landmarks = landmark_names

        if skip_model:
            return {
                "response": None,
                "interaction_id": state.previous_interaction_id,
                "context": state.last_weather,
                "landmarks": state.last_landmarks,
                "persona": TUTOR_PERSONAS.get(state.personality, TUTOR_PERSONAS["coach"])["name"],
                "activity_mode": state.activity_mode,
            }

        context_lines = [f"Current Location: {state.location}"]
        if state.last_weather and state.last_weather.get("temperature"):
            temp = state.last_weather["temperature"].get("degrees", "unknown")
            unit = state.last_weather["temperature"].get("unit", "F")
            desc = state.last_weather.get("description", {}).get("text", "unknown")
            context_lines.append(f"Weather: {temp}°{unit[:1]}, {desc}")
        if state.last_landmarks:
            context_lines.append(f"Nearby Landmarks: {', '.join(state.last_landmarks)}")
        env_summary = "\n".join(context_lines)

        prompt = f"{env_summary}\n\nStudent says: {user_message}"
        sys_inst = self.build_system_instruction(
            state.personality, state.activity_mode, env_summary=env_summary
        )

        interaction, model_used = self._call_model(
            system_instruction=sys_inst,
            prompt=prompt,
            previous_interaction_id=state.previous_interaction_id,
        )
        reply_text = interaction.output_text or ""
        latency_ms = int((time.time() - t0) * 1000)

        state.previous_interaction_id = interaction.id
        state.turn_count += 1

        self.logger.log_turn(
            session_id=session_id,
            persona=state.personality,
            activity_mode=state.activity_mode,
            location=state.location,
            user_input=user_message,
            tutor_response=reply_text,
            input_modality=input_modality,
            user_email=user_email,
            interaction_id=interaction.id,
            model_used=model_used,
            latency_ms=latency_ms,
        )

        return {
            "response": reply_text,
            "interaction_id": interaction.id,
            "turn_count": state.turn_count,
            "persona": TUTOR_PERSONAS.get(state.personality, TUTOR_PERSONAS["coach"])["name"],
            "activity_mode": state.activity_mode,
            "model_used": model_used,
            "context": state.last_weather,
            "landmarks": state.last_landmarks,
        }

    def explain_turn(self, user_text: str, tutor_text: str) -> str:
        """Provide a concise English grammar & vocab breakdown for a specific exchange."""
        prompt = (
            f"Student said (Spanish): {user_text}\n"
            f"Tutor replied (Spanish): {tutor_text}\n\n"
            "Give a concise English breakdown (3–5 bullet points max): "
            "(1) key grammar structures used (e.g., subjunctive triggers, preterite/imperfect, DOP/IOP, commands), "
            "(2) any subtle errors or more natural phrasing for the student, and "
            "(3) 2–3 notable vocabulary/idiom translations."
        )
        interaction, _ = self._call_model(
            system_instruction="You are a concise, encouraging Spanish grammar explainer.",
            prompt=prompt,
            thinking_level="low",
            store=False,
        )
        return (interaction.output_text or "").strip()

    def finalize_session(
        self,
        *,
        session_id: str,
        personality: str = "coach",
        activity_mode: str = "conversation",
        location: str = "San Diego, CA",
        extra_turns: Optional[list[dict[str, str]]] = None,
        refresh_skills: bool = False,
    ) -> dict[str, Any]:
        result = self.logger.finalize_session(
            genai_client=self.genai_client,
            session_id=session_id,
            persona=personality,
            activity_mode=activity_mode,
            location=location,
            extra_turns=extra_turns,
            refresh_skills=refresh_skills,
        )
        if result.get("skills_refreshed"):
            self.get_skills_context(force_refresh=True)
        self.reset_session(session_id)
        return result
