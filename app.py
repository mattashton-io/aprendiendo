import os
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request

from activities.practice_engine import PRACTICE_MODULES, PracticeRegistry
from geo_context import get_environment_context
from learning_optimizer import run_daily_rollup
from tutor import ACTIVITY_MODES, TUTOR_PERSONAS, TutorRole
from voice import VoiceService

load_dotenv()

app = Flask(__name__)

# Single TutorRole, VoiceService & PracticeRegistry instances own all interactions and activities
tutor = TutorRole()
voice = VoiceService(api_key=tutor.api_key)
practice_registry = PracticeRegistry(bucket_name=tutor.bucket_name, project_id=tutor.project_id)


def _extract_iap_email() -> str:
    raw = request.headers.get("X-Goog-Authenticated-User-Email", "")
    if ":" in raw:
        return raw.split(":", 1)[1]
    return raw


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/health", methods=["GET"])
def health():
    return jsonify(
        {
            "status": "ok",
            "model": tutor.model,
            "bucket": tutor.bucket_name,
            "user": _extract_iap_email() or "local",
        }
    )


@app.route("/chat", methods=["POST"])
def chat():
    payload = request.get_json(silent=True) or {}
    user_message = payload.get("message", "")
    location_input = payload.get("location", "San Diego, CA")
    lat = payload.get("lat")
    lng = payload.get("lng")
    personality_type = payload.get("personality", "coach")
    activity_mode = payload.get("activity_mode", "conversation")
    session_id = payload.get("session_id", "default")
    previous_interaction_id = payload.get("previous_interaction_id")
    input_modality = payload.get("input_modality", "text")
    context_only = bool(payload.get("context_only", False))

    try:
        result = tutor.respond(
            user_message=user_message,
            location=location_input,
            lat=float(lat) if lat is not None else None,
            lng=float(lng) if lng is not None else None,
            personality=personality_type,
            activity_mode=activity_mode,
            session_id=session_id,
            previous_interaction_id=previous_interaction_id,
            input_modality=input_modality,
            user_email=_extract_iap_email(),
            skip_model=context_only,
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/voice/live-token", methods=["POST"])
def voice_live_token():
    """Mint a short-lived Ephemeral Token for browser WebSocket connection to gemini-4-live."""
    payload = request.get_json(silent=True) or {}
    personality = payload.get("personality", "coach")
    activity_mode = payload.get("activity_mode", "conversation")
    location = payload.get("location", "San Diego, CA")
    lat = payload.get("lat")
    lng = payload.get("lng")

    try:
        weather_data, landmarks = get_environment_context(
            location=location,
            lat=float(lat) if lat is not None else None,
            lng=float(lng) if lng is not None else None,
        )
        env_lines = [f"Current Location: {weather_data.get('location', location)}"]
        if weather_data.get("temperature"):
            t = weather_data["temperature"]
            d = weather_data.get("description", {}).get("text", "")
            env_lines.append(f"Weather: {t.get('degrees')}°{str(t.get('unit', 'F'))[:1]}, {d}")
        if landmarks:
            env_lines.append(f"Nearby Landmarks: {', '.join(landmarks)}")

        sys_inst = tutor.build_system_instruction(
            personality_key=personality,
            activity_mode=activity_mode,
            env_summary="\n".join(env_lines),
        )
        token_info = voice.mint_live_token(
            system_instruction=sys_inst,
            personality=personality,
        )
        return jsonify(token_info)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/voice/transcribe", methods=["POST"])
def voice_transcribe():
    """Transcribe Push-to-Talk learner audio verbatim via gemini-3.5-transcribe."""
    if "audio" not in request.files:
        return jsonify({"error": "Missing 'audio' file field"}), 400
    f = request.files["audio"]
    audio_bytes = f.read()
    if not audio_bytes:
        return jsonify({"error": "Empty audio payload"}), 400
    mime_type = (f.mimetype or "audio/webm").split(";")[0].strip()

    try:
        transcript = voice.transcribe_audio(audio_bytes, mime_type=mime_type)
        return jsonify({"transcript": transcript})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/voice/speak", methods=["POST"])
def voice_speak():
    """Synthesize persona-matched Spanish WAV audio via gemini-3.8-flash-lite-tts."""
    payload = request.get_json(silent=True) or {}
    text = (payload.get("text") or "").strip()
    personality = payload.get("personality", "coach")
    slow = bool(payload.get("slow", False))
    if not text:
        return jsonify({"error": "Missing text"}), 400

    try:
        wav_bytes, mime_type = voice.synthesize_speech(
            text=text, personality=personality, slow=slow
        )
        return Response(wav_bytes, mimetype=mime_type)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/tutor/explain", methods=["POST"])
def tutor_explain():
    payload = request.get_json(silent=True) or {}
    user_text = payload.get("user_text", "")
    tutor_text = payload.get("tutor_text", "")
    if not tutor_text:
        return jsonify({"error": "Missing tutor_text"}), 400
    try:
        explanation = tutor.explain_turn(user_text=user_text, tutor_text=tutor_text)
        return jsonify({"explanation": explanation})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/tutor/session/save", methods=["POST"])
def save_session():
    payload = request.get_json(silent=True) or {}
    session_id = payload.get("session_id", "default")
    personality = payload.get("personality", "coach")
    activity_mode = payload.get("activity_mode", "conversation")
    location = payload.get("location", "San Diego, CA")
    extra_turns = payload.get("extra_turns") or []
    refresh_skills = bool(payload.get("refresh_skills", False))

    try:
        result = tutor.finalize_session(
            session_id=session_id,
            personality=personality,
            activity_mode=activity_mode,
            location=location,
            extra_turns=extra_turns,
            refresh_skills=refresh_skills,
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/tutor/reset", methods=["POST"])
def reset_tutor():
    payload = request.get_json(silent=True) or {}
    session_id = payload.get("session_id", "default")
    tutor.reset_session(session_id)
    return jsonify({"status": "reset", "session_id": session_id})


@app.route("/tutor/skills", methods=["GET"])
def tutor_skills():
    force = request.args.get("refresh", "").lower() in ("1", "true", "yes")
    skills_md = tutor.get_skills_context(force_refresh=force)
    return jsonify(
        {
            "skills": skills_md,
            "personas": {k: v["name"] for k, v in TUTOR_PERSONAS.items()},
            "activity_modes": {k: v["label"] for k, v in ACTIVITY_MODES.items()},
            "model": tutor.model,
        }
    )


def _normalize_module_id(module_id: str) -> str:
    return "por_para" if module_id == "por-para" else module_id


@app.route("/activities/modules", methods=["GET"])
def activities_modules():
    return jsonify({"modules": practice_registry.list_modules()})


@app.route("/activities/<module_id>/next", methods=["GET"])
def activity_next(module_id: str):
    mid = _normalize_module_id(module_id)
    if mid not in PRACTICE_MODULES:
        return jsonify({"error": f"Unknown activity module: {module_id}"}), 404
    exclude_id = request.args.get("exclude_id")
    try:
        return jsonify(practice_registry.get(mid).get_next_card(exclude_id=exclude_id))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/activities/<module_id>/answer", methods=["POST"])
def activity_answer(module_id: str):
    mid = _normalize_module_id(module_id)
    if mid not in PRACTICE_MODULES:
        return jsonify({"error": f"Unknown activity module: {module_id}"}), 404
    payload = request.get_json(silent=True) or {}
    card_id = payload.get("card_id", "")
    choice = payload.get("choice", "")
    try:
        return jsonify(practice_registry.get(mid).submit_answer(card_id=card_id, choice=choice))
    except (ValueError, KeyError) as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/activities/<module_id>/generate", methods=["POST"])
def activity_generate(module_id: str):
    mid = _normalize_module_id(module_id)
    if mid not in PRACTICE_MODULES:
        return jsonify({"error": f"Unknown activity module: {module_id}"}), 404
    payload = request.get_json(silent=True) or {}
    count = min(int(payload.get("count", 5)), 10)
    location = payload.get("location", "San Diego, CA")
    try:
        res = practice_registry.get(mid).generate_adaptive_cards(
            genai_client=tutor.genai_client,
            count=count,
            location=location,
        )
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/activities/<module_id>/save-log", methods=["POST"])
def activity_save_log(module_id: str):
    mid = _normalize_module_id(module_id)
    if mid not in PRACTICE_MODULES:
        return jsonify({"error": f"Unknown activity module: {module_id}"}), 404
    payload = request.get_json(silent=True) or {}
    round_items = payload.get("round_items") or []
    try:
        return jsonify(practice_registry.get(mid).save_round_log(round_items))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/jobs/daily-rollup", methods=["POST"])
def jobs_daily_rollup():
    """Offload daily practice counters & chat logs to GCS Markdown + re-synthesize SKILLS.md."""
    payload = request.get_json(silent=True) or {}
    target_date = payload.get("date")
    refresh_skills = bool(payload.get("refresh_skills", True))
    try:
        result = run_daily_rollup(
            genai_client=tutor.genai_client,
            practice_registry=practice_registry,
            bucket_name=tutor.bucket_name,
            project_id=tutor.project_id,
            target_date=target_date,
            refresh_skills=refresh_skills,
        )
        if result.get("skills_updated"):
            tutor.get_skills_context(force_refresh=True)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=True)
