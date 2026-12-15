from fastmcp import FastMCP
import requests
from google import genai
from google.cloud import secretmanager
import os
from dotenv import load_dotenv

load_dotenv()

mcp = FastMCP("aprendiendo_mcp")

TRANSLATE_MODEL = os.getenv("GEMINI_TRANSLATE_MODEL", "gemini-4-hydrogen")
TRANSLATE_THINKING_LEVEL = os.getenv("GEMINI_TRANSLATE_THINKING_LEVEL", "low")

def get_secret(secret_name):
    """Fetch a secret from Secret Manager or environment variable"""
    env_name = secret_name.split('/')[-1].upper()
    # Try environment variable first for ease of local dev
    # if os.getenv(env_name):
    #     return os.getenv(env_name)
    
    try:
        client = secretmanager.SecretManagerServiceClient()
        response = client.access_secret_version(request={"name": secret_name})
        return response.payload.data.decode("UTF-8")
    except Exception as e:
        print(e)
        return os.getenv(env_name)


def get_maps_api_key():
    return get_secret("projects/396631018769/secrets/stay-classy-sd-v2-weather/versions/latest")

def get_gemini_api_key():
    if os.getenv("GEMINI_API_KEY"):
        return os.getenv("GEMINI_API_KEY")
    key = get_secret("projects/396631018769/secrets/optics-app-gemini/versions/latest")
    if key:
        return key
    try:
        from ingest_lessons import resolve_gemini_api_key
        return resolve_gemini_api_key()
    except Exception:
        return None

def geocode_location(location: str):
    """Helper to geocode a location string using Google Maps Geocoding API"""
    api_key = get_maps_api_key()
    if not api_key:
        raise Exception("Maps API Key not found")
        
    geocode_url = f"https://maps.googleapis.com/maps/api/geocode/json?address={location}&key={api_key}"
    resp = requests.get(geocode_url).json()
    
    if resp['status'] != 'OK':
        raise Exception(f"Geocoding error: {resp.get('status')}")
        
    if not resp['results']:
        raise Exception("Location not found")
        
    lat = resp['results'][0]['geometry']['location']['lat']
    lng = resp['results'][0]['geometry']['location']['lng']
    formatted_address = resp['results'][0]['formatted_address']
    
    return lat, lng, formatted_address

@mcp.tool()
def get_location_context(location_input: str):
    """
    Turns a location string or IP-based search into Lat/Lng and formatted address.
    """
    try:
        lat, lng, address = geocode_location(location_input)
        return {
            "latitude": lat,
            "longitude": lng,
            "address": address
        }
    except Exception as e:
        return {"error": str(e)}

@mcp.tool()
def get_weather_context(location: str):
    """
    Fetches current weather conditions (temperature and description) for a location.
    """
    try:
        api_key = get_maps_api_key() # Using Maps key if it covers Weather, or a separate one
        lat, lng, address = geocode_location(location)
        
        # Using a standard OpenWeatherMap or Google Weather if available. 
        # For now, let's use the pattern from virginia-weather (Google Weather API)
        url = f"https://weather.googleapis.com/v1/currentConditions?key={api_key}&location={lat},{lng}"
        response = requests.get(url).json()
        
        if "error" in response:
            return {"error": response.get('error', {}).get('message', 'Unknown error')}
            
        return {
            "location": address,
            "temperature": response.get("temperature"),
            "description": response.get("condition"),
            "raw": response
        }
    except Exception as e:
        return {"error": str(e)}

@mcp.tool()
def get_nearby_landmarks(location: str, type: str = "park"):
    """
    Fetches nearby landmarks (parks, cafes, etc.) for a location to provide conversational context.
    """
    try:
        api_key = get_maps_api_key()
        lat, lng, address = geocode_location(location)
        
        # Google Places API (Nearby Search)
        url = f"https://maps.googleapis.com/maps/api/place/nearbysearch/json?location={lat},{lng}&radius=1500&type={type}&key={api_key}"
        resp = requests.get(url).json()
        
        if resp['status'] != 'OK' and resp['status'] != 'ZERO_RESULTS':
            return {"error": f"Places API error: {resp.get('status')}"}
            
        results = resp.get('results', [])
        landmarks = [
            {"name": r['name'], "vicinity": r.get('vicinity'), "rating": r.get('rating')}
            for r in results[:3] # Just get the top 3
        ]
        
        return {
            "location": address,
            "landmarks": landmarks
        }
    except Exception as e:
        return {"error": str(e)}

@mcp.tool()
def translate_to_spanish(text: str):
    """
    Translates context strings or phrases to Spanish using Gemini 4 Hydrogen.
    """
    try:
        api_key = get_gemini_api_key()
        if not api_key:
            return {"error": "Gemini API Key not found"}
            
        client = genai.Client(api_key=api_key)
        interaction = client.interactions.create(
            model=TRANSLATE_MODEL,
            system_instruction="You are a concise Spanish translator for a language tutor. Return only the natural Spanish translation.",
            input=f"Translate the following English text to natural Spanish: {text}",
            generation_config={
                "thinking_level": TRANSLATE_THINKING_LEVEL,
            },
            store=False,
        )
        return {"translated_text": (interaction.output_text or "").strip()}
    except Exception as e:
        return {"error": str(e)}

if __name__ == "__main__":
    mcp.run(transport="http")
