"""
Location, Weather, and Nearby Landmarks context provider for Aprendiendo.

Supports:
- Browser GPS coordinates (lat, lng) with reverse geocoding
- City/address strings (e.g. "San Diego, CA")
- Primary: Google Maps Geocoding, Places Nearby Search, and Google Weather API (via MAPS_API_KEY)
- Automatic Fallback / Gap-Filler: Open-Meteo (free, no API key required)
"""

import os
from typing import Any, Optional

import requests
from google.cloud import secretmanager

DEFAULT_PROJECT_ID = os.getenv("GCP_PROJECT_ID", "aprendiendo-517200")

# WMO Weather interpretation codes for Open-Meteo fallback
WMO_CODES: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Foggy",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    71: "Slight snow",
    73: "Moderate snow",
    75: "Heavy snow",
    80: "Rain showers",
    81: "Moderate rain showers",
    82: "Heavy rain showers",
    95: "Thunderstorm",
}

_MAPS_KEY_CACHE: Optional[str] = None


def resolve_maps_api_key() -> Optional[str]:
    """Resolve Google Maps API key from env or Secret Manager (aprendiendo-517200/maps-api-key)."""
    global _MAPS_KEY_CACHE
    if os.getenv("MAPS_API_KEY"):
        return os.environ["MAPS_API_KEY"].strip()
    if _MAPS_KEY_CACHE:
        return _MAPS_KEY_CACHE

    try:
        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{DEFAULT_PROJECT_ID}/secrets/maps-api-key/versions/latest"
        resp = client.access_secret_version(request={"name": name})
        _MAPS_KEY_CACHE = resp.payload.data.decode("utf-8").strip()
        return _MAPS_KEY_CACHE
    except Exception:
        return None


def _geocode_address(location: str, api_key: Optional[str]) -> Optional[tuple[float, float, str]]:
    if api_key:
        try:
            url = "https://maps.googleapis.com/maps/api/geocode/json"
            r = requests.get(url, params={"address": location, "key": api_key}, timeout=6).json()
            if r.get("status") == "OK" and r.get("results"):
                top = r["results"][0]
                loc = top["geometry"]["location"]
                return float(loc["lat"]), float(loc["lng"]), top.get("formatted_address", location)
        except Exception:
            pass

    # Open-Meteo Geocoding fallback (no API key required)
    try:
        city_query = location.split(",")[0].strip()
        r = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city_query, "count": 1, "language": "en", "format": "json"},
            timeout=6,
        ).json()
        if r.get("results"):
            top = r["results"][0]
            label = ", ".join(p for p in [top.get("name"), top.get("admin1"), top.get("country_code")] if p)
            return float(top["latitude"]), float(top["longitude"]), label or location
    except Exception:
        pass
    return None


def _reverse_geocode(lat: float, lng: float, api_key: Optional[str]) -> str:
    if api_key:
        try:
            url = "https://maps.googleapis.com/maps/api/geocode/json"
            r = requests.get(url, params={"latlng": f"{lat},{lng}", "key": api_key}, timeout=6).json()
            if r.get("status") == "OK" and r.get("results"):
                # Prefer locality/neighborhood formatted address
                for res in r["results"]:
                    types = res.get("types", [])
                    if "locality" in types or "neighborhood" in types:
                        return res.get("formatted_address", f"{lat:.3f}, {lng:.3f}")
                return r["results"][0].get("formatted_address", f"{lat:.3f}, {lng:.3f}")
        except Exception:
            pass
    return f"{lat:.3f}, {lng:.3f}"


def _fetch_google_weather(lat: float, lng: float, api_key: str) -> Optional[dict[str, Any]]:
    try:
        url = "https://weather.googleapis.com/v1/currentConditions:lookup"
        r = requests.get(
            url,
            params={
                "key": api_key,
                "location.latitude": lat,
                "location.longitude": lng,
                "unitsSystem": "IMPERIAL",
            },
            timeout=6,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if "error" in data:
            return None
        temp = data.get("temperature", {})
        cond = data.get("weatherCondition", {}).get("description", {})
        degrees = temp.get("degrees")
        if degrees is None:
            return None
        return {
            "source": "google_weather",
            "temperature": {"degrees": degrees, "unit": temp.get("unit", "FAHRENHEIT")},
            "description": {"text": cond.get("text", "Clear")},
        }
    except Exception:
        return None


def _fetch_open_meteo_weather(lat: float, lng: float) -> Optional[dict[str, Any]]:
    try:
        r = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lng,
                "current": "temperature_2m,weather_code",
                "temperature_unit": "fahrenheit",
            },
            timeout=6,
        )
        if r.status_code != 200:
            return None
        current = r.json().get("current", {})
        temp = current.get("temperature_2m")
        code = int(current.get("weather_code", 0))
        if temp is None:
            return None
        return {
            "source": "open_meteo",
            "temperature": {"degrees": round(float(temp), 1), "unit": "FAHRENHEIT"},
            "description": {"text": WMO_CODES.get(code, "Mild")},
        }
    except Exception:
        return None


def _fetch_nearby_landmarks(lat: float, lng: float, api_key: Optional[str]) -> list[str]:
    if not api_key:
        return []
    try:
        url = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"
        r = requests.get(
            url,
            params={
                "location": f"{lat},{lng}",
                "radius": 2000,
                "type": "park",
                "key": api_key,
            },
            timeout=6,
        ).json()
        if r.get("status") == "OK":
            return [item["name"] for item in r.get("results", [])[:3] if item.get("name")]
    except Exception:
        pass
    return []


def get_environment_context(
    location: str = "San Diego, CA",
    lat: Optional[float] = None,
    lng: Optional[float] = None,
) -> tuple[dict[str, Any], list[str]]:
    """
    Resolve location (GPS lat/lng or text), fetch weather (Google Weather -> Open-Meteo fallback),
    and fetch nearby parks/landmarks (Google Places).
    """
    api_key = resolve_maps_api_key()
    address = location

    if lat is not None and lng is not None:
        address = _reverse_geocode(lat, lng, api_key)
    else:
        geo = _geocode_address(location, api_key)
        if geo:
            lat, lng, address = geo

    weather_info: Optional[dict[str, Any]] = None
    landmarks: list[str] = []

    if lat is not None and lng is not None:
        if api_key:
            weather_info = _fetch_google_weather(lat, lng, api_key)
            landmarks = _fetch_nearby_landmarks(lat, lng, api_key)
        if not weather_info:
            weather_info = _fetch_open_meteo_weather(lat, lng)

    context: dict[str, Any] = {
        "location": address,
        "latitude": lat,
        "longitude": lng,
    }
    if weather_info:
        context["temperature"] = weather_info["temperature"]
        context["description"] = weather_info["description"]
        context["weather_source"] = weather_info["source"]

    return context, landmarks
