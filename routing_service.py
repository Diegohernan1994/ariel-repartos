import json
import math
import urllib.parse
import urllib.request

from db import get_cached_geocode, save_cached_geocode, update_delivery

# Bounding box Córdoba Capital y Gran Córdoba (Villa Allende, Carlos Paz, La Calera, Alta Gracia, Río Ceballos, etc.)
CORDOBA_BOUNDS = {
    "south": -31.85,
    "west": -64.75,
    "north": -31.05,
    "east": -63.80,
}

SLOT_PRIORITY = {
    "manana": 0,
    "siesta": 1,
    "tarde": 2,
    "noche": 3,
    "cualquiera": 4,
}

SLOT_LABELS = {
    "manana": "Mañana (hasta 13:00)",
    "siesta": "Siesta (13:00 a 16:00)",
    "tarde": "Tarde (16:00 a 20:00)",
    "noche": "Noche (desde 20:00)",
    "cualquiera": "Sin horario fijo",
}


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _normalize_query(address: str, locality: str) -> str:
    clean_addr = (address or "").strip()
    clean_loc = (locality or "Córdoba").strip()
    low = clean_addr.lower()
    parts = [clean_addr]
    if clean_loc.lower() not in low:
        parts.append(clean_loc)
    if "córdoba" not in " ".join(parts).lower() and "cordoba" not in " ".join(parts).lower():
        parts.append("Córdoba")
    if "argentina" not in " ".join(parts).lower():
        parts.append("Argentina")
    return ", ".join([p for p in parts if p])


def geocode_address(address: str, locality: str = "Córdoba", google_api_key: str = "") -> dict:
    full_query = _normalize_query(address, locality)
    cache_key = full_query.lower().strip()
    cached = get_cached_geocode(cache_key)
    if cached:
        return {
            "status": "ok",
            "formatted_address": cached["formatted_address"],
            "locality": cached["locality"],
            "lat": cached["lat"],
            "lng": cached["lng"],
            "provider": cached["provider"] + " (cache)",
        }

    # 1. Google Geocoding API (if configured)
    if google_api_key:
        params = urllib.parse.urlencode(
            {
                "address": full_query,
                "key": google_api_key,
                "region": "ar",
                "language": "es",
                "components": "country:AR",
                "bounds": f"{CORDOBA_BOUNDS['south']},{CORDOBA_BOUNDS['west']}|{CORDOBA_BOUNDS['north']},{CORDOBA_BOUNDS['east']}",
            }
        )
        url = f"https://maps.googleapis.com/maps/api/geocode/json?{params}"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("status") == "OK" and data.get("results"):
                best = data["results"][0]
                loc_obj = best["geometry"]["location"]
                lat = float(loc_obj["lat"])
                lng = float(loc_obj["lng"])
                formatted = best.get("formatted_address") or full_query
                save_cached_geocode(cache_key, formatted, locality or "Córdoba", lat, lng, "google")
                return {
                    "status": "ok",
                    "formatted_address": formatted,
                    "locality": locality or "Córdoba",
                    "lat": lat,
                    "lng": lng,
                    "provider": "google",
                }
        except Exception:
            pass

    # 2. Free fallback: OpenStreetMap Nominatim bounded to Córdoba
    params = urllib.parse.urlencode(
        {
            "q": full_query,
            "format": "jsonv2",
            "limit": 1,
            "countrycodes": "ar",
            "addressdetails": 1,
            "viewbox": f"{CORDOBA_BOUNDS['west']},{CORDOBA_BOUNDS['north']},{CORDOBA_BOUNDS['east']},{CORDOBA_BOUNDS['south']}",
            "bounded": 1,
        }
    )
    url = f"https://nominatim.openstreetmap.org/search?{params}"
    try:
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "ArielRepartosCordoba/1.0 (+https://ariel.gdtwo.com)",
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            results = json.loads(resp.read().decode("utf-8"))
        if isinstance(results, list) and results:
            best = results[0]
            lat = float(best["lat"])
            lng = float(best["lon"])
            addr_det = best.get("address") or {}
            found_loc = (
                addr_det.get("city")
                or addr_det.get("town")
                or addr_det.get("village")
                or locality
                or "Córdoba"
            )
            formatted = best.get("display_name") or full_query
            save_cached_geocode(cache_key, formatted, found_loc, lat, lng, "nominatim")
            return {
                "status": "ok",
                "formatted_address": formatted,
                "locality": found_loc,
                "lat": lat,
                "lng": lng,
                "provider": "nominatim",
            }
    except Exception:
        pass

    return {
        "status": "failed",
        "formatted_address": full_query,
        "locality": locality or "Córdoba",
        "lat": None,
        "lng": None,
        "provider": "none",
    }


def _nearest_neighbor_order(start_lat: float, start_lng: float, stops: list[dict]) -> list[dict]:
    remaining = list(stops)
    ordered = []
    cur_lat, cur_lng = start_lat, start_lng
    while remaining:
        best_idx = 0
        best_dist = float("inf")
        for i, st in enumerate(remaining):
            d = haversine_km(cur_lat, cur_lng, st["lat"], st["lng"])
            if d < best_dist:
                best_dist = d
                best_idx = i
        chosen = remaining.pop(best_idx)
        ordered.append(chosen)
        cur_lat, cur_lng = chosen["lat"], chosen["lng"]

    # Simple 2-opt refinement keeping start fixed
    if len(ordered) >= 4:
        improved = True
        while improved:
            improved = False
            for i in range(len(ordered) - 1):
                for j in range(i + 1, len(ordered)):
                    prev_lat = start_lat if i == 0 else ordered[i - 1]["lat"]
                    prev_lng = start_lng if i == 0 else ordered[i - 1]["lng"]
                    cur_cost = haversine_km(prev_lat, prev_lng, ordered[i]["lat"], ordered[i]["lng"])
                    new_cost = haversine_km(prev_lat, prev_lng, ordered[j]["lat"], ordered[j]["lng"])
                    if j + 1 < len(ordered):
                        cur_cost += haversine_km(ordered[j]["lat"], ordered[j]["lng"], ordered[j + 1]["lat"], ordered[j + 1]["lng"])
                        new_cost += haversine_km(ordered[i]["lat"], ordered[i]["lng"], ordered[j + 1]["lat"], ordered[j + 1]["lng"])
                    if new_cost + 0.05 < cur_cost:
                        ordered[i : j + 1] = reversed(ordered[i : j + 1])
                        improved = True
    return ordered


def build_google_maps_leg_url(origin_coord: str, stops: list[dict]) -> str:
    """Build a direct Google Maps navigation URL for up to 10 stops (9 waypoints + 1 destination)."""
    if not stops:
        return ""
    coords = [f"{s['lat']:.6f},{s['lng']:.6f}" for s in stops]
    destination = coords[-1]
    waypoints = coords[:-1]
    params = {
        "api": "1",
        "origin": origin_coord,
        "destination": destination,
        "travelmode": "driving",
    }
    if waypoints:
        params["waypoints"] = "|".join(waypoints)
    return "https://www.google.com/maps/dir/?" + urllib.parse.urlencode(params, safe=",|")


def build_optimized_route(deliveries: list[dict], settings: dict, persist_order: bool = True) -> dict:
    origin_lat = float(settings.get("origin_lat") or -31.4166867)
    origin_lng = float(settings.get("origin_lng") or -64.1834193)
    origin_address = settings.get("origin_address") or "Plaza San Martín, Córdoba, Argentina"

    active = [d for d in deliveries if d.get("status") in ("pendiente", "en_camino")]
    located = [d for d in active if d.get("lat") is not None and d.get("lng") is not None]
    unlocated = [d for d in active if d.get("lat") is None or d.get("lng") is None]

    # Group by time_slot respecting schedule priority first, then optimize distance inside each block
    buckets: dict[str, list[dict]] = {k: [] for k in SLOT_PRIORITY.keys()}
    for item in located:
        slot = item.get("time_slot") or "cualquiera"
        if slot not in buckets:
            slot = "cualquiera"
        buckets[slot].append(item)

    ordered_stops: list[dict] = []
    cur_lat, cur_lng = origin_lat, origin_lng

    for slot_key in sorted(SLOT_PRIORITY.keys(), key=lambda k: SLOT_PRIORITY[k]):
        group = buckets[slot_key]
        if not group:
            continue
        # Within a slot, if some stops have tight deadlines (time_to), process tighter windows first
        group.sort(key=lambda x: (x.get("time_to") or "99:99", x.get("time_from") or "99:99"))
        optimized_group = _nearest_neighbor_order(cur_lat, cur_lng, group)
        ordered_stops.extend(optimized_group)
        cur_lat = optimized_group[-1]["lat"]
        cur_lng = optimized_group[-1]["lng"]

    # Compute distances and persist route_order
    total_km = 0.0
    prev_lat, prev_lng = origin_lat, origin_lng
    enriched_stops = []
    for idx, stop in enumerate(ordered_stops, start=1):
        leg_km = round(haversine_km(prev_lat, prev_lng, stop["lat"], stop["lng"]) * 1.28, 2)  # urban road factor
        total_km += leg_km
        prev_lat, prev_lng = stop["lat"], stop["lng"]
        if persist_order and stop.get("id"):
            update_delivery(int(stop["id"]), {"route_order": idx})
        enriched = dict(stop)
        enriched["route_order"] = idx
        enriched["leg_km"] = leg_km
        enriched["slot_label"] = SLOT_LABELS.get(stop.get("time_slot") or "cualquiera", "Sin horario fijo")
        enriched["maps_single_url"] = (
            f"https://www.google.com/maps/search/?api=1&query={stop['lat']:.6f},{stop['lng']:.6f}"
        )
        enriched_stops.append(enriched)

    # Split into Google Maps legs (max 9 waypoints + 1 destination = 10 stops per link)
    MAX_PER_LEG = 10
    legs = []
    leg_origin_coord = f"{origin_lat:.6f},{origin_lng:.6f}"
    leg_origin_label = origin_address
    for i in range(0, len(enriched_stops), MAX_PER_LEG):
        chunk = enriched_stops[i : i + MAX_PER_LEG]
        leg_num = (i // MAX_PER_LEG) + 1
        legs.append(
            {
                "leg_number": leg_num,
                "label": f"Tramo {leg_num} (Paradas {i + 1} a {i + len(chunk)})",
                "origin_label": leg_origin_label,
                "stop_count": len(chunk),
                "google_maps_url": build_google_maps_leg_url(leg_origin_coord, chunk),
                "stops": chunk,
            }
        )
        last_stop = chunk[-1]
        leg_origin_coord = f"{last_stop['lat']:.6f},{last_stop['lng']:.6f}"
        leg_origin_label = last_stop["address_raw"]

    est_minutes = int(round((total_km / 24.0) * 60 + len(enriched_stops) * 5)) if enriched_stops else 0

    return {
        "origin": {
            "address": origin_address,
            "lat": origin_lat,
            "lng": origin_lng,
        },
        "total_stops": len(enriched_stops),
        "unlocated_count": len(unlocated),
        "unlocated_stops": unlocated,
        "total_km": round(total_km, 1),
        "estimated_minutes": est_minutes,
        "ordered_stops": enriched_stops,
        "legs": legs,
    }
