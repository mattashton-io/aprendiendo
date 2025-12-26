import os
import json
import asyncio
import mcp_server
from flask import Flask, render_template, jsonify, request
from fastmcp.client import Client
from fastmcp.client.transports import StreamableHttpTransport
from google import genai
from google.cloud import secretmanager
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)

def get_secret(secret_name):
    """Fetch a secret from Secret Manager or environment variable"""
    env_name = secret_name.split('/')[-1].upper()
    if os.getenv(env_name):
        return os.getenv(env_name)
    
    try:
        client = secretmanager.SecretManagerServiceClient()
        response = client.access_secret_version(request={"name": secret_name})
        return response.payload.data.decode("UTF-8")
    except Exception:
        return os.getenv(env_name)

GEMINI_API_KEY = mcp_server.get_gemini_api_key()
MCP_URL = os.getenv("MCP_URL", "http://127.0.0.1:8000/mcp")

# Initialize Gemini Client (New google-genai SDK)
genai_client = genai.Client(api_key=GEMINI_API_KEY)

PERSONALITIES = {
    "casual": "You are a friendly, casual Spanish tutor from Mexico City. Use informal 'tú' and common Mexican slang like '¡Qué onda!' or 'chido'. Talk like a young friend.",
    "formal": "You are a distinguished, formal Spanish professor from Madrid. Use the 'vosotros' form and formal 'usted'. Your tone is academic, precise, and very polite. Use Castilian Spanish conventions."
}

SYSTEM_PROMPT_BASE = (
    "Your goal is to teach Spanish by talking about the user's current environment. "
    "Use data provided (location, weather, landmarks) to ask specific questions. "
    "If it's raining in the user's location, ask if they want to play golf (jugar golf) or stay inside (quedarse en casa). "
    "If there are parks nearby, mention them. "
    "Respond primarily in Spanish, but provide English translations in parentheses if the Spanish is complex. "
    "Keep responses short and encouraging."
)

@app.route('/')
def index():
    return render_template('index.html')

async def call_mcp_tool(tool_name, arguments):
    async with Client(StreamableHttpTransport(url=MCP_URL)) as client:
        return await client.call_tool(tool_name, arguments=arguments)

def extract_mcp_data(result):
    if hasattr(result, 'structured_content') and result.structured_content:
        return result.structured_content
    if hasattr(result, 'content') and result.content:
        for content in result.content:
            if content.type == 'text':
                try:
                    return json.loads(content.text)
                except json.JSONDecodeError:
                    return content.text
    return None

@app.route('/chat', methods=['POST'])
def chat():
    user_message = request.json.get('message', '')
    location_input = request.json.get('location', 'San Diego, CA')
    personality_type = request.json.get('personality', 'casual')
    
    personality_prompt = PERSONALITIES.get(personality_type, PERSONALITIES['casual'])
    full_system_prompt = f"{personality_prompt}\n\n{SYSTEM_PROMPT_BASE}"
    
    try:
        # 1. Get location, weather, and landmarks from MCP
        weather_result = asyncio.run(call_mcp_tool("get_weather_context", {"location": location_input}))
        weather_data = extract_mcp_data(weather_result)
        
        landmarks_result = asyncio.run(call_mcp_tool("get_nearby_landmarks", {"location": location_input}))
        landmarks_data = extract_mcp_data(landmarks_result)
        
        # 2. Build the context string for Gemini
        context = f"Current Location: {location_input}\n"
        if weather_data and not isinstance(weather_data, str) and 'error' not in weather_data:
            temp = weather_data.get('temperature', 'unknown')
            desc = weather_data.get('description', 'unknown')
            context += f"Weather: {temp}, {desc}\n"
        
        if landmarks_data and not isinstance(landmarks_data, str) and 'landmarks' in landmarks_data:
            names = [l['name'] for l in landmarks_data['landmarks']]
            context += f"Nearby Landmarks: {', '.join(names)}\n"
            
        # 3. Call Gemini
        prompt = f"{context}\nUser says: {user_message}\n\nTutor response:"
        
        response = genai_client.models.generate_content(
            model="gemini-3-flash-preview",
            config=genai.types.GenerateContentConfig(
                system_instruction=full_system_prompt
            ),
            contents=prompt
        )
        
        return jsonify({
            'response': response.text,
            'context': weather_data
        })
        
    except Exception as e:
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
