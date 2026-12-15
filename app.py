import os
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

from tutor import TUTOR_PERSONAS, TutorRole

load_dotenv()

app = Flask(__name__)

# Single TutorRole instance owns all AI interactions, SKILLS.md context, and MCP lookups
tutor = TutorRole()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/chat", methods=["POST"])
def chat():
    payload = request.get_json(silent=True) or {}
    user_message = payload.get("message", "")
    location_input = payload.get("location", "San Diego, CA")
    personality_type = payload.get("personality", "coach")
    session_id = payload.get("session_id", "default")
    previous_interaction_id = payload.get("previous_interaction_id")
    context_only = bool(payload.get("context_only", False))

    try:
        result = tutor.respond(
            user_message=user_message,
            location=location_input,
            personality=personality_type,
            session_id=session_id,
            previous_interaction_id=previous_interaction_id,
            skip_model=context_only,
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
            "model": tutor.model,
        }
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=True)
