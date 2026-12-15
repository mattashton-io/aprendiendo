"""
Tutor Role & Context Manager for Aprendiendo.

Encapsulates the AI Spanish Tutor persona, real-time environmental context (weather,
location, landmarks via MCP), learner progress awareness (SKILLS.md from GCS or local
disk), and stateful multi-turn Interactions API orchestration.
"""

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from fastmcp.client import Client as FastMCPClient
from fastmcp.client.transports import StreamableHttpTransport
from google import genai
from google.cloud import storage

from ingest_lessons import DEFAULT_BUCKET, DEFAULT_PROJECT_ID, resolve_gemini_api_key

LOCAL_SKILLS_PATH = Path(__file__).parent / "SKILLS.md"

TUTOR_PERSONAS: dict[str, dict[str, str]] = {
    "casual": {
        "name": "Mateo (Mexico City)",
        "style": (
            "You are Mateo, a friendly, casual Spanish tutor from Mexico City. "
            "Use informal 'tú' and natural Mexican expressions like '¡Qué onda!', 'chido', or 'qué padre'. "
            "Talk like a warm, encouraging friend."
        ),
    },
    "formal": {
        "name": "Profesora Elena (Madrid)",
        "style": (
            "You are Profesora Elena, a distinguished, formal Spanish professor from Madrid. "
            "Use Castilian Spanish conventions ('vosotros' and formal 'usted' as appropriate). "
            "Your tone is academic, precise, and warmly polite."
        ),
    },
    "coach": {
        "name": "Coach Sofía (Progress-Driven)",
        "style": (
            "You are Coach Sofía, a structured 1-on-1 Spanish tutor continuing directly from the "
            "student's Wyzant tutoring sessions. Actively target the student's current growth areas "
            "from SKILLS.md (e.g., Preterite vs. Imperfect, DOP/IOP, 'se' constructions, adverbs), "
            "offer brief inline corrections in brackets when helpful, and celebrate mastery."
        ),
    },
}

PEDAGOGICAL_RULES = (
    "Role & Pedagogy:\n"
    "- You are the dedicated Spanish Tutor responsible for driving natural, confidence-building conversation.\n"
    "- Weave the user's real-time environment (location, weather, nearby landmarks) naturally into questions.\n"
    "- If it is raining, ask if they want to play golf (jugar al golf) or stay inside (quedarse en casa).\n"
    "- If parks or landmarks are nearby, reference them in Spanish.\n"
    "- Respond primarily in Spanish calibrated to the learner's profile in SKILLS.md, adding brief English "
    "translations in parentheses only for complex phrases or new vocabulary.\n"
    "- Gently correct recurring grammar mistakes (max 1–2 concise notes) without derailing the flow.\n"
    "- Keep responses concise (2–4 sentences) and end with an engaging follow-up question."
)


@dataclass
class TutorSessionState:
    session_id: str
    personality: str = "coach"
    location: str = "San Diego, CA"
    previous_interaction_id: Optional[str] = None
    turn_count: int = 0
    last_weather: Optional[dict[str, Any]] = None
    last_landmarks: list[str] = field(default_factory=list)


class TutorRole:
    """AI Tutor Persona that owns all Gemini interactions and context management."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        mcp_url: Optional[str] = None,
        model: Optional[str] = None,
        thinking_level: Optional[str] = None,
        bucket_name: Optional[str] = None,
        project_id: Optional[str] = None,
        skills_cache_ttl: int = 300,
    ) -> None:
        self.api_key = api_key or resolve_gemini_api_key()
        self.mcp_url = mcp_url or os.getenv("MCP_URL", "http://127.0.0.1:8000/mcp")
        self.model = model or os.getenv("GEMINI_TUTOR_MODEL", "gemini-4-hydrogen")
        self.thinking_level = thinking_level or os.getenv("GEMINI_TUTOR_THINKING_LEVEL", "medium")
        self.bucket_name = bucket_name or os.getenv("GCS_LESSONS_BUCKET", DEFAULT_BUCKET)
        self.project_id = project_id or os.getenv("GCP_PROJECT_ID", DEFAULT_PROJECT_ID)
        self.skills_cache_ttl = skills_cache_ttl

        self.genai_client = genai.Client(
            api_key=self.api_key,
            http_options={"timeout": 60_000},
        )
        self._skills_cache: str = ""
        self._skills_loaded_at: float = 0.0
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
        # 1. Try GCS first so webhook updates are reflected automatically
        try:
            storage_client = storage.Client(
                project=self.project_id,
                client_options={"quota_project_id": self.project_id},
            )
            blob = storage_client.bucket(self.bucket_name).blob("SKILLS.md")
            if blob.exists():
                text = blob.download_as_text(encoding="utf-8")
        except Exception:
            pass

        # 2. Fallback to local SKILLS.md
        if not text and LOCAL_SKILLS_PATH.exists():
            text = LOCAL_SKILLS_PATH.read_text(encoding="utf-8")

        self._skills_cache = text.strip()
        self._skills_loaded_at = now
        return self._skills_cache

    def get_or_create_session(
        self,
        session_id: str,
        personality: str = "coach",
        location: str = "San Diego, CA",
        previous_interaction_id: Optional[str] = None,
    ) -> TutorSessionState:
        state = self._sessions.get(session_id)
        if state is None:
            state = TutorSessionState(
                session_id=session_id,
                personality=personality,
                location=location,
                previous_interaction_id=previous_interaction_id,
            )
            self._sessions[session_id] = state
        else:
            if state.personality != personality:
                state.personality = personality
                state.previous_interaction_id = None
                state.turn_count = 0
            state.location = location
            if previous_interaction_id:
                state.previous_interaction_id = previous_interaction_id
        return state

    def reset_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    async def _call_mcp_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        async with FastMCPClient(StreamableHttpTransport(url=self.mcp_url)) as client:
            return await client.call_tool(tool_name, arguments=arguments)

    @staticmethod
    def _extract_mcp_data(result: Any) -> Any:
        if hasattr(result, "structured_content") and result.structured_content:
            return result.structured_content
        if hasattr(result, "content") and result.content:
            for content in result.content:
                if content.type == "text":
                    try:
                        return json.loads(content.text)
                    except json.JSONDecodeError:
                        return content.text
        return None

    def fetch_environment_context(self, location: str) -> tuple[Optional[dict[str, Any]], list[str]]:
        """Fetch live weather and nearby landmarks via MCP, failing gracefully if offline."""
        weather_data = None
        landmark_names: list[str] = []

        try:
            weather_res = asyncio.run(
                self._call_mcp_tool("get_weather_context", {"location": location})
            )
            parsed = self._extract_mcp_data(weather_res)
            if isinstance(parsed, dict) and "error" not in parsed:
                weather_data = parsed
        except Exception:
            weather_data = None

        try:
            landmarks_res = asyncio.run(
                self._call_mcp_tool("get_nearby_landmarks", {"location": location})
            )
            parsed = self._extract_mcp_data(landmarks_res)
            if isinstance(parsed, dict) and "landmarks" in parsed:
                landmark_names = [l["name"] for l in parsed["landmarks"] if "name" in l]
        except Exception:
            landmark_names = []

        return weather_data, landmark_names

    def build_system_instruction(self, personality_key: str) -> str:
        persona = TUTOR_PERSONAS.get(personality_key, TUTOR_PERSONAS["coach"])
        skills_md = self.get_skills_context()

        parts = [
            f"Persona ({persona['name']}):\n{persona['style']}",
            PEDAGOGICAL_RULES,
        ]
        if skills_md:
            # Cap skills context cleanly while preserving all directives
            parts.append(
                "Learner Progress Profile (from SKILLS.md — use this to personalize level, "
                "target grammar, and vocabulary):\n"
                + skills_md[:12000]
            )
        return "\n\n".join(parts)

    def respond(
        self,
        user_message: str,
        location: str = "San Diego, CA",
        personality: str = "coach",
        session_id: str = "default",
        previous_interaction_id: Optional[str] = None,
        skip_model: bool = False,
    ) -> dict[str, Any]:
        """Handle a full tutor turn: environment context + SKILLS.md + Gemini Interactions API."""
        state = self.get_or_create_session(
            session_id=session_id,
            personality=personality,
            location=location,
            previous_interaction_id=previous_interaction_id,
        )

        weather_data, landmark_names = self.fetch_environment_context(location)
        if weather_data:
            state.last_weather = weather_data
        if landmark_names:
            state.last_landmarks = landmark_names

        if skip_model:
            return {
                "response": None,
                "interaction_id": state.previous_interaction_id,
                "context": state.last_weather,
                "landmarks": state.last_landmarks,
                "persona": TUTOR_PERSONAS.get(state.personality, TUTOR_PERSONAS["coach"])["name"],
            }

        context_lines = [f"Current Location: {location}"]
        if state.last_weather:
            temp = state.last_weather.get("temperature", "unknown")
            desc = state.last_weather.get("description", "unknown")
            context_lines.append(f"Weather: {temp}, {desc}")
        if state.last_landmarks:
            context_lines.append(f"Nearby Landmarks: {', '.join(state.last_landmarks)}")

        prompt = "\n".join(context_lines) + f"\n\nStudent says: {user_message}"

        interaction_kwargs: dict[str, Any] = {
            "model": self.model,
            "system_instruction": self.build_system_instruction(state.personality),
            "input": prompt,
            "generation_config": {
                "thinking_level": self.thinking_level,
            },
            "timeout": 60.0,
        }
        if state.previous_interaction_id:
            interaction_kwargs["previous_interaction_id"] = state.previous_interaction_id

        try:
            interaction = self.genai_client.interactions.create(**interaction_kwargs)
        except Exception as exc:
            fallback = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")
            if ("429" in str(exc) or "503" in str(exc)) and self.model != fallback:
                interaction_kwargs["model"] = fallback
                interaction_kwargs.pop("previous_interaction_id", None)
                interaction = self.genai_client.interactions.create(**interaction_kwargs)
            else:
                raise

        state.previous_interaction_id = interaction.id
        state.turn_count += 1

        return {
            "response": interaction.output_text,
            "interaction_id": interaction.id,
            "turn_count": state.turn_count,
            "persona": TUTOR_PERSONAS.get(state.personality, TUTOR_PERSONAS["coach"])["name"],
            "context": state.last_weather,
            "landmarks": state.last_landmarks,
        }
