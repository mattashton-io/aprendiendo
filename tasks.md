# **Aprendiendo Project Roadmap** 

Implementing a conversational Spanish tutor that uses real-time context (Weather, Location) to drive language learning.

## **Phase 1: Infrastructure & API Setup**

* [x] Initialize the repository structure based on the virginia-weather pattern.  
* [x] Configure Google Cloud Secret Manager to hold:  
  * MAPS_API_KEY (Geocoding & Maps)  
  * WEATHER_API_KEY (Current conditions)  
  * GEMINI_API_KEY (Language model)  
* [x] Set up Dockerfile and requirements.txt ensuring google-genai and fastmcp are included.

## **Phase 2: Contextual Data Layer (MCP Server)**

*Reference: ryan-sessions/virginia-weather/mcp_server.py*

* [x] Create mcp_server.py to serve as the context provider.  
* [x] **Tool: get_location_context**: Implement geocoding to turn IP/User input into Lat/Lng.  
* [x] **Tool: get_weather_context**: Implement a function similar to get_current_conditions in virginia-weather to fetch temp and description (e.g., "slight drizzle").  
* [x] **Tool: translate_to_spanish**: Create a helper that uses Gemini to translate context strings for the tutor's internal logic.

## **Phase 3: Conversational Logic (AI Tutor)**

*Reference: ryan-sessions/stay-classy-sd-v2/app.py*

* [x] Develop the Tutor System Prompt:  
  "You are a friendly Spanish tutor. Your goal is to teach Spanish by talking about the user's current environment. Use data provided (location, weather) to ask specific questions. If it's raining in San Diego, ask if they want to play golf or stay inside."  
* [x] Implement a POST /chat endpoint in app.py that:  
  1. Calls the MCP tools to get current San Diego weather.  
  2. Feeds that weather data + User's previous message into Gemini.  
  3. Instructs Gemini to respond in Spanish with a specific question related to the weather.

## **Phase 4: Frontend Implementation**

*Reference: ryan-sessions/virginia-weather/templates/index.html*

* [x] Build a responsive chat UI using Tailwind CSS.  
* [x] Add "Context Chips" at the top that show the current weather/location being used by the AI (e.g., "📍 San Diego, 60°F, Drizzle").  
* [x] Implement a "Help" button that translates the AI's Spanish question back to English if the user is stuck.

## **Phase 5: Vibe Coding Refinements**

* [x] Add "Tutor Personalities": Allow switching between a "Casual Friend" from Mexico City or a "Formal Professor" from Madrid.  
* [x] Integrate local landmarks via Google Maps Places API to ask about nearby parks or cafes in Spanish.
