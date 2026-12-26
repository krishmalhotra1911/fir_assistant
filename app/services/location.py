"""
app/services/location.py
------------------------
Finds the nearest police station using Google Maps Places API,
with a free OpenStreetMap (Nominatim + Overpass) fallback when
GOOGLE_MAPS_API_KEY is not configured.
"""

from urllib.parse import quote_plus

import httpx

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)
settings = get_settings()

PLACES_NEARBY_URL = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"
PLACE_DETAILS_URL = "https://maps.googleapis.com/maps/api/place/details/json"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"


def build_directions_url(
    latitude: float | None = None,
    longitude: float | None = None,
    destination_query: str | None = None,
) -> str:
    """Build a clickable Google Maps directions or search URL."""
    if latitude is not None and longitude is not None:
        return (
            f"https://www.google.com/maps/dir/?api=1"
            f"&destination={latitude},{longitude}&travelmode=driving"
        )
    if destination_query:
        return f"https://www.google.com/maps/search/?api=1&query={quote_plus(destination_query)}"
    return "https://www.google.com/maps/search/?api=1&query=nearest+police+station"


def build_station_search_url(location_text: str) -> str:
    """Build a Google Maps search link for police stations near a text address."""
    return build_directions_url(destination_query=f"police station near {location_text}")


async def _osm_geocode(location_text: str) -> tuple[float, float] | None:
    """Geocode a text address/area into (lat, lng) using free OSM Nominatim."""
    try:
        async with httpx.AsyncClient(
            timeout=8.0,
            headers={"User-Agent": "FIR-Assistant-India/1.0"},
        ) as client:
            resp = await client.get(
                NOMINATIM_URL,
                params={"q": f"{location_text}, India", "format": "json", "limit": 1},
            )
            resp.raise_for_status()
            results = resp.json()
            if results:
                return float(results[0]["lat"]), float(results[0]["lon"])
    except Exception as e:
        logger.warning("OSM geocode failed for '%s': %s", location_text, e)
    return None


async def _osm_nearest_police_station(
    latitude: float, longitude: float
) -> dict | None:
    """Find nearest police station via free OpenStreetMap Overpass API."""
    query = (
        f'[out:json][timeout:8];'
        f'(node["amenity"="police"](around:5000,{latitude},{longitude});'
        f'way["amenity"="police"](around:5000,{latitude},{longitude}););'
        f'out center 5;'
    )
    try:
        async with httpx.AsyncClient(
            timeout=10.0,
            headers={"User-Agent": "FIR-Assistant-India/1.0"},
        ) as client:
            resp = await client.post(OVERPASS_URL, data={"data": query})
            resp.raise_for_status()
            elements = resp.json().get("elements", [])

        if not elements:
            return None

        # Pick closest element by squared Euclidean distance
        def _coords(el: dict) -> tuple[float, float]:
            if "lat" in el and "lon" in el:
                return float(el["lat"]), float(el["lon"])
            center = el.get("center", {})
            return float(center.get("lat", latitude)), float(center.get("lon", longitude))

        elements.sort(
            key=lambda el: (
                (_coords(el)[0] - latitude) ** 2 + (_coords(el)[1] - longitude) ** 2
            )
        )
        best = elements[0]
        tags = best.get("tags", {})
        st_lat, st_lng = _coords(best)
        name = tags.get("name") or tags.get("name:en") or "Local Police Station"
        addr_parts = [
            tags.get("addr:street"),
            tags.get("addr:suburb") or tags.get("addr:city"),
        ]
        address = ", ".join(p for p in addr_parts if p) or f"Near ({st_lat:.4f}, {st_lng:.4f})"
        phone = tags.get("phone") or tags.get("contact:phone")

        return {
            "name": name,
            "address": address,
            "phone": phone,
            "place_id": None,
            "latitude": st_lat,
            "longitude": st_lng,
            "directions_url": build_directions_url(latitude=st_lat, longitude=st_lng),
        }
    except Exception as e:
        logger.warning("OSM Overpass police lookup failed: %s", e)
        return None


async def find_police_station_by_text(location_text: str) -> dict | None:
    """Resolve a text location (e.g. 'Connaught Place, Delhi') to nearest police station."""
    if not location_text or not location_text.strip():
        return None
    coords = await _osm_geocode(location_text.strip())
    if coords:
        station = await find_nearest_police_station(coords[0], coords[1])
        if station:
            return station
    return {
        "name": f"Police Station near {location_text.strip()}",
        "address": location_text.strip(),
        "phone": None,
        "place_id": None,
        "latitude": None,
        "longitude": None,
        "directions_url": build_station_search_url(location_text.strip()),
    }


async def find_nearest_police_station(
    latitude: float, longitude: float
) -> dict | None:
    """
    Query Google Maps Places API for the nearest police station,
    or fall back to free OpenStreetMap Overpass API.
    Always includes a clickable `directions_url`.
    """
    fallback_url = build_directions_url(
        destination_query=f"police station near {latitude},{longitude}"
    )

    if not settings.google_maps_api_key or settings.google_maps_api_key in ("placeholder", "AIza..."):
        osm_station = await _osm_nearest_police_station(latitude, longitude)
        if osm_station:
            return osm_station
        logger.warning("Google Maps API key not configured and OSM unavailable — returning map search link")
        return {
            "name": "Nearest Police Station (Google Maps)",
            "address": f"Near GPS ({latitude:.4f}, {longitude:.4f})",
            "phone": None,
            "place_id": None,
            "latitude": latitude,
            "longitude": longitude,
            "directions_url": fallback_url,
        }

    params = {
        "location": f"{latitude},{longitude}",
        "radius": 5000,
        "type": "police",
        "key": settings.google_maps_api_key,
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(PLACES_NEARBY_URL, params=params)
            response.raise_for_status()
            data = response.json()

        results = data.get("results", [])
        if not results:
            osm_station = await _osm_nearest_police_station(latitude, longitude)
            if osm_station:
                return osm_station
            return {
                "name": "Nearest Police Station (Google Maps)",
                "address": f"Near GPS ({latitude:.4f}, {longitude:.4f})",
                "phone": None,
                "place_id": None,
                "latitude": latitude,
                "longitude": longitude,
                "directions_url": fallback_url,
            }

        station = results[0]
        place_id = station.get("place_id")
        name = station.get("name", "Unknown Police Station")
        vicinity = station.get("vicinity", "")
        loc = station.get("geometry", {}).get("location", {})
        st_lat = loc.get("lat")
        st_lng = loc.get("lng")

        phone = await _get_place_phone(place_id) if place_id else None
        directions_url = (
            build_directions_url(latitude=st_lat, longitude=st_lng)
            if st_lat is not None and st_lng is not None
            else build_directions_url(destination_query=f"{name} {vicinity}".strip())
        )

        logger.info("Nearest police station: %s at %s", name, vicinity)
        return {
            "name": name,
            "address": vicinity,
            "phone": phone,
            "place_id": place_id,
            "latitude": st_lat,
            "longitude": st_lng,
            "directions_url": directions_url,
        }

    except httpx.HTTPError as e:
        logger.error("Google Maps API HTTP error: %s", e)
        osm_station = await _osm_nearest_police_station(latitude, longitude)
        if osm_station:
            return osm_station
        return {
            "name": "Nearest Police Station (Google Maps)",
            "address": f"Near GPS ({latitude:.4f}, {longitude:.4f})",
            "phone": None,
            "place_id": None,
            "latitude": latitude,
            "longitude": longitude,
            "directions_url": fallback_url,
        }
    except Exception as e:
        logger.error("Location lookup failed: %s", e)
        return None


async def _get_place_phone(place_id: str) -> str | None:
    """Fetch formatted phone number from Place Details API."""
    params = {
        "place_id": place_id,
        "fields": "formatted_phone_number",
        "key": settings.google_maps_api_key,
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(PLACE_DETAILS_URL, params=params)
        resp.raise_for_status()
        result = resp.json().get("result", {})
    return result.get("formatted_phone_number")
