"""
Hybrid Gemini Voice Layer for Aprendiendo.

Provides:
1. Gemini 4 Live (`gemini-4-live`) Ephemeral Token minting (`v1beta`) for real-time
   bidirectional browser WebSocket voice calls with barge-in and dual transcription.
2. Gemini 3.5 Transcribe (`gemini-3.5-transcribe`, `v1beta`) verbatim Speech-to-Text
   for Push-to-Talk voice answers (preserving exact learner grammar/conjugation slips).
3. Gemini 3.8 Flash-Lite TTS (`gemini-3.8-flash-lite-tts`, `v1beta`) persona-matched
   Spanish Text-to-Speech returning playable WAV audio (`audio/wav`).
"""

import base64
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from google import genai
from google.genai import types

from ingest_lessons import resolve_gemini_api_key

LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-4-live")
STT_MODEL = os.getenv("GEMINI_STT_MODEL", "gemini-3.5-transcribe")
TTS_MODEL = os.getenv("GEMINI_TTS_MODEL", "gemini-3.8-flash-lite-tts")

PERSONA_VOICE_CONFIG: dict[str, dict[str, str]] = {
    "coach": {
        "voice": "Kore",
        "style": "warm, encouraging Latin American Spanish tutor speaking clearly",
        "slow_style": "warm, patient Latin American Spanish tutor speaking slowly and clearly for a language learner",
    },
    "casual": {
        "voice": "Puck",
        "style": "friendly, upbeat young Mexican Spanish speaker from Mexico City, natural conversational pace",
        "slow_style": "friendly Mexican Spanish speaker speaking slowly and distinctly",
    },
    "formal": {
        "voice": "Aoede",
        "style": "articulate, poised Castilian Spanish professor from Madrid, polite academic tone",
        "slow_style": "articulate Castilian Spanish professor from Madrid speaking slowly and clearly",
    },
}


class VoiceService:
    """Manages Gemini Live ephemeral tokens, verbatim STT, and persona TTS."""

    def __init__(self, api_key: Optional[str] = None) -> None:
        self.api_key = api_key or resolve_gemini_api_key()
        self.client_beta = genai.Client(
            api_key=self.api_key,
            http_options={"api_version": "v1beta"},
        )

    def mint_live_token(
        self,
        *,
        system_instruction: str,
        personality: str = "coach",
        ttl_minutes: int = 30,
    ) -> dict[str, Any]:
        """Mint a single-use Ephemeral Token locked to gemini-4-live + persona voice."""
        vcfg = PERSONA_VOICE_CONFIG.get(personality, PERSONA_VOICE_CONFIG["coach"])
        now = datetime.now(timezone.utc)
        expire_time = now + timedelta(minutes=ttl_minutes)
        new_session_expire_time = now + timedelta(minutes=2)

        live_config = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=vcfg["voice"]
                    )
                )
            ),
            system_instruction=types.Content(
                parts=[types.Part(text=system_instruction)]
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )

        token_obj = self.client_beta.auth_tokens.create(
            config=types.CreateAuthTokenConfig(
                uses=1,
                expire_time=expire_time,
                new_session_expire_time=new_session_expire_time,
                live_connect_constraints=types.LiveConnectConstraints(
                    model=f"models/{LIVE_MODEL}",
                    config=live_config,
                ),
            )
        )

        return {
            "token": token_obj.name,
            "model": f"models/{LIVE_MODEL}",
            "voice": vcfg["voice"],
            "ws_url": (
                "wss://generativelanguage.googleapis.com/ws/"
                "google.ai.generativelanguage.v1beta.GenerativeService."
                f"BidiGenerateContentConstrained?access_token={token_obj.name}"
            ),
            "expires_at": expire_time.isoformat(),
        }

    def transcribe_audio(self, audio_bytes: bytes, mime_type: str = "audio/webm") -> str:
        """Transcribe learner speech verbatim via gemini-3.5-transcribe (preserving grammar slips)."""
        b64 = base64.b64encode(audio_bytes).decode("ascii")
        interaction = self.client_beta.interactions.create(
            model=STT_MODEL,
            input=[
                {
                    "type": "audio",
                    "data": b64,
                    "mime_type": mime_type,
                }
            ],
            generation_config={
                "transcription_config": {
                    "mode": {"type": "verbatim"}
                }
            },
            store=False,
            timeout=60.0,
        )
        return (interaction.output_text or "").strip()

    def synthesize_speech(
        self,
        text: str,
        personality: str = "coach",
        slow: bool = False,
    ) -> tuple[bytes, str]:
        """Generate persona-matched Spanish WAV audio via gemini-3.8-flash-lite-tts."""
        vcfg = PERSONA_VOICE_CONFIG.get(personality, PERSONA_VOICE_CONFIG["coach"])
        style = vcfg["slow_style"] if slow else vcfg["style"]

        interaction = self.client_beta.interactions.create(
            model=TTS_MODEL,
            input=[
                {
                    "type": "user_input",
                    "content": [
                        {
                            "type": "text",
                            "text": text,
                            "annotations": [
                                {
                                    "type": "speech_metadata",
                                    "style": style,
                                }
                            ],
                        }
                    ],
                }
            ],
            response_format={"type": "audio"},
            generation_config={
                "speech_config": [{"voice": vcfg["voice"]}],
            },
            store=False,
            timeout=60.0,
        )

        audio_out = interaction.output_audio
        if not audio_out or not audio_out.data:
            raise RuntimeError("TTS model returned no audio output.")

        wav_bytes = base64.b64decode(audio_out.data)
        mime_type = getattr(audio_out, "mime_type", None) or "audio/wav"
        return wav_bytes, mime_type
