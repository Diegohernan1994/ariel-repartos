import json
import math
import re
import urllib.parse
import urllib.request
from datetime import datetime

from db import get_cached_geocode, now_cordoba, save_cached_geocode, update_delivery

# Bounding box Córdoba Capital y Gran Córdoba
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

SLOT_DEFAULT_WINDOWS = {
    "manana": (9 * 60, 13 * 60),
    "siesta": (13 * 60, 16 * 60),
    "tarde": (16 * 60, 20 * 60),
    "noche": (20 * 60, 22 * 60),
    "cualquiera": (9 * 60, 21 * 60),
}

DWELL_MINUTES = 6  # minutos promedio para estacionar y entregar cada paquete
MAX_IDLE_GAP_MINUTES = 45  # si hay >45 min muertos obligatorios entre paradas, conviene otra salida/turno
MAX_STOPS_PER_GMAPS_LEG = 9  # hasta 9 paradas como waypoints + destino regreso a base (Misswapas) en URL de Google Maps
MOBILE_GMAPS_WAYPOINTS = 3  # Límite de los enlaces abiertos en navegadores móviles.


def _parse_hhmm_to_min(val: str) -> int | None:
    if not val or ":" not in val:
        return None
    try:
        h, m = val.strip().split(":", 1)
        hh, mm = int(h), int(m)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh * 60 + mm
    except Exception:
        return None
    return None


def _min_to_hhmm(total_min: int) -> str:
    mins = max(0, int(round(total_min))) % (24 * 60)
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _fmt_duration(minutes: int) -> str:
    m = max(0, int(round(minutes)))
    h, rem = divmod(m, 60)
    if h == 0:
        return f"{rem} min"
    if rem == 0:
        return f"{h}h"
    return f"{h}h {rem}m"


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _est_drive_min_haversine(lat1: float, lng1: float, lat2: float, lng2: float) -> tuple[float, int]:
    km = round(haversine_km(lat1, lng1, lat2, lng2) * 1.28, 2)
    # Velocidad urbana realista en Córdoba ~28 km/h promedio (avenidas + semáforos)
    mins = max(3, int(round((km / 28.0) * 60)))
    return km, mins


def _clean_street_prefix(address: str) -> str:
    clean = (address or "").strip()
    clean = re.sub(r"^\s*calle\s+", "", clean, flags=re.I)
    return clean.strip()


def _strip_house_number(address: str) -> str:
    clean = _clean_street_prefix(address)
    clean = re.sub(r"\b(?:piso|depto|dpto|dto|pb|manzana|mz|lote|lt|casa|torre)\b.*$", "", clean, flags=re.I).strip(" ,.-")
    clean = re.sub(r"\s+\d{1,5}[a-z]?\s*$", "", clean, flags=re.I).strip(" ,.-")
    return clean


def _normalize_query(address: str, locality: str) -> str:
    clean_addr = _clean_street_prefix(address)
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


def _query_google_geocode(full_query: str, locality: str, google_api_key: str) -> dict | None:
    if not google_api_key:
        return None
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
            loc_type = best["geometry"].get("location_type", "")
            return {
                "formatted_address": best.get("formatted_address") or full_query,
                "locality": locality or "Córdoba",
                "lat": float(loc_obj["lat"]),
                "lng": float(loc_obj["lng"]),
                "provider": "google",
                "is_approx": loc_type in ("APPROXIMATE", "GEOMETRIC_CENTER"),
            }
    except Exception:
        return None
    return None


def _query_nominatim(full_query: str, locality: str) -> dict | None:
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
                "User-Agent": "ArielRepartosCordoba/1.0 (+https://ariel-repartos.gdtwo.com)",
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            results = json.loads(resp.read().decode("utf-8"))
        if isinstance(results, list) and results:
            best = results[0]
            addr_det = best.get("address") or {}
            found_loc = (
                addr_det.get("city")
                or addr_det.get("town")
                or addr_det.get("village")
                or locality
                or "Córdoba"
            )
            return {
                "formatted_address": best.get("display_name") or full_query,
                "locality": found_loc,
                "lat": float(best["lat"]),
                "lng": float(best["lon"]),
                "provider": "nominatim",
                "is_approx": False,
            }
    except Exception:
        return None
    return None


def geocode_address(address: str, locality: str = "Córdoba", google_api_key: str = "") -> dict:
    full_query = _normalize_query(address, locality)
    cache_key = full_query.lower().strip()
    cached = get_cached_geocode(cache_key)
    if cached:
        is_approx = ":approx" in (cached.get("provider") or "")
        return {
            "status": "approx" if is_approx else "ok",
            "formatted_address": cached["formatted_address"],
            "locality": cached["locality"],
            "lat": cached["lat"],
            "lng": cached["lng"],
            "provider": cached["provider"] + " (cache)",
        }

    hit = _query_google_geocode(full_query, locality, google_api_key) or _query_nominatim(full_query, locality)
    if hit:
        status = "approx" if hit.get("is_approx") else "ok"
        prov = hit["provider"] + (":approx" if status == "approx" else "")
        save_cached_geocode(cache_key, hit["formatted_address"], hit["locality"], hit["lat"], hit["lng"], prov)
        return {
            "status": status,
            "formatted_address": hit["formatted_address"],
            "locality": hit["locality"],
            "lat": hit["lat"],
            "lng": hit["lng"],
            "provider": prov,
        }

    street_only = _strip_house_number(address)
    fallback_candidates = []
    if street_only and street_only.lower() != _clean_street_prefix(address).lower():
        fallback_candidates.append(street_only)
    bare_street = re.sub(r"^\s*(?:av\.?|avenida|bv\.?|boulevard|bulevar|pasaje|pje\.?)\s+", "", street_only, flags=re.I).strip()
    if bare_street and bare_street.lower() not in {c.lower() for c in fallback_candidates}:
        fallback_candidates.append(bare_street)

    for cand in fallback_candidates:
        cand_query = _normalize_query(cand, locality)
        fb_hit = _query_google_geocode(cand_query, locality, google_api_key) or _query_nominatim(cand_query, locality)
        if fb_hit:
            prov = fb_hit["provider"] + ":approx"
            formatted = f"Más cercana registrada: {fb_hit['formatted_address']}"
            save_cached_geocode(cache_key, formatted, fb_hit["locality"], fb_hit["lat"], fb_hit["lng"], prov)
            return {
                "status": "approx",
                "formatted_address": formatted,
                "locality": fb_hit["locality"],
                "lat": fb_hit["lat"],
                "lng": fb_hit["lng"],
                "provider": prov,
            }

    return {
        "status": "failed",
        "formatted_address": full_query,
        "locality": locality or "Córdoba",
        "lat": None,
        "lng": None,
        "provider": "none",
    }


def _fetch_osrm_route(points: list[tuple[float, float]]) -> dict | None:
    """Fetch real street distances, durations and geometry from OSRM for a sequence of (lat, lng) points."""
    if len(points) < 2:
        return None
    coords = ";".join(f"{lng:.6f},{lat:.6f}" for lat, lng in points)
    url = f"https://router.project-osrm.org/route/v1/driving/{coords}?overview=simplified&geometries=geojson&steps=false"
    try:
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "ArielRepartosCordoba/1.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("code") == "Ok" and data.get("routes"):
            r = data["routes"][0]
            legs = []
            for leg in r.get("legs", []):
                km = round((leg.get("distance") or 0.0) / 1000.0, 2)
                # Factor 1.15 por tráfico urbano/semáforos en Córdoba
                mins = max(2, int(round(((leg.get("duration") or 0.0) / 60.0) * 1.15)))
                legs.append((km, mins))
            # GeoJSON returns [lng, lat], convert to [lat, lng] for Leaflet
            geom_coords = [
                [round(pt[1], 5), round(pt[0], 5)]
                for pt in (r.get("geometry", {}).get("coordinates") or [])
            ]
            return {"legs": legs, "geometry": geom_coords, "provider": "osrm"}
    except Exception:
        return None
    return None


def _stop_window(stop: dict) -> tuple[int, int]:
    slot = stop.get("time_slot") or "cualquiera"
    def_from, def_to = SLOT_DEFAULT_WINDOWS.get(slot, (9 * 60, 21 * 60))
    wf = _parse_hhmm_to_min(stop.get("time_from") or "")
    wt = _parse_hhmm_to_min(stop.get("time_to") or "")
    if wf is None and wt is None:
        return def_from, def_to
    if wf is None:
        wf = max(7 * 60, wt - 120)
    if wt is None:
        wt = min(22 * 60, wf + 120)
    if wt < wf:
        wt = wf + 60
    return wf, wt


def _order_stops_time_aware(origin_lat: float, origin_lng: float, stops: list[dict]) -> list[dict]:
    """Order stops respecting exact time windows [win_from, win_to] and minimizing travel + idle waiting."""
    if len(stops) <= 1:
        return list(stops)

    remaining = []
    for s in stops:
        wf, wt = _stop_window(s)
        remaining.append((wf, wt, s))

    # Start by picking the earliest-closing / earliest-opening stop near origin
    remaining.sort(key=lambda x: (x[1], x[0]))
    first_wf, first_wt, first_stop = remaining.pop(0)
    ordered = [first_stop]

    _, drive0 = _est_drive_min_haversine(origin_lat, origin_lng, first_stop["lat"], first_stop["lng"])
    # Ideal start of first stop: late enough to avoid unnecessary wait for stop 2, but within [first_wf, first_wt]
    cur_time = first_wf + DWELL_MINUTES
    cur_lat, cur_lng = first_stop["lat"], first_stop["lng"]

    while remaining:
        best_idx = 0
        best_score = float("inf")
        for i, (wf, wt, st) in enumerate(remaining):
            km, drive = _est_drive_min_haversine(cur_lat, cur_lng, st["lat"], st["lng"])
            arr = cur_time + drive
            wait = max(0, wf - arr)
            late = max(0, arr - wt)
            # Strong penalty for arriving late, moderate penalty for long wait, plus drive time and urgency
            urgency = (wt - cur_time) * 0.08
            score = drive + (wait * 1.15) + (late * 12.0) + max(0.0, urgency)
            if score < best_score:
                best_score = score
                best_idx = i

        wf, wt, chosen = remaining.pop(best_idx)
        _, drive = _est_drive_min_haversine(cur_lat, cur_lng, chosen["lat"], chosen["lng"])
        cur_time = max(cur_time + drive, wf) + DWELL_MINUTES
        cur_lat, cur_lng = chosen["lat"], chosen["lng"]
        ordered.append(chosen)

    return ordered


def _compute_optimal_departure(
    origin_lat: float,
    origin_lng: float,
    stops: list[dict],
    leg_durations: list[int],
    manual_dep_min: int | None = None,
) -> int:
    """Compute the best departure time for a shift so all stops fit in their time windows with minimal waiting."""
    if not stops:
        return 9 * 60
    if manual_dep_min is not None:
        return manual_dep_min

    # Find the latest departure time D that still meets every stop's win_to (or minimizes waiting on stops 1..k)
    # Without waiting, arrival at stop i is D + sum(drive_0..i) + i * DWELL
    cum_offset = 0
    latest_feasible = 23 * 60
    earliest_useful = 23 * 60

    for i, st in enumerate(stops):
        cum_offset += leg_durations[i]
        wf, wt = _stop_window(st)
        # To not arrive after wt: D + cum_offset <= wt -> D <= wt - cum_offset
        latest_feasible = min(latest_feasible, wt - cum_offset)
        # Earliest useful departure so we don't wait before stop i: D >= wf - cum_offset
        earliest_useful = min(earliest_useful, wf - cum_offset) if i == 0 else max(earliest_useful, wf - cum_offset)
        cum_offset += DWELL_MINUTES

    # Pick latest_feasible if it reduces idle waiting compared to earliest_useful, capped with 10 min safety margin
    # Also ensure we don't depart earlier than needed for stop 0's win_from
    wf0, wt0 = _stop_window(stops[0])
    min_dep_stop0 = wf0 - leg_durations[0]
    max_dep_stop0 = wt0 - leg_durations[0]

    # Target: as late as possible within [min_dep_stop0, latest_feasible - 10] so waiting before stop 1..n is minimized
    safe_latest = latest_feasible - 10
    if safe_latest >= min_dep_stop0:
        dep = min(max_dep_stop0 - 5, max(min_dep_stop0, min(earliest_useful, safe_latest)))
    else:
        dep = min_dep_stop0

    # Round down to nearest 5 minutes for a clean human recommendation (e.g. 10:25 instead of 10:27)
    dep = max(6 * 60, int(dep // 5) * 5)
    return dep


def _compute_departure_window(
    stops: list[dict],
    leg_durations: list[int],
    chosen_dep_min: int,
    not_before: int = 0,
) -> tuple[int, int]:
    """Compute [earliest_ok, latest_ok] departure time window for a shift so all stops stay within their time windows."""
    if not stops:
        return chosen_dep_min, chosen_dep_min + 15

    cum_offset = 0
    latest_feasible = 23 * 60
    for i, st in enumerate(stops):
        cum_offset += leg_durations[i]
        _, wt = _stop_window(st)
        latest_feasible = min(latest_feasible, wt - cum_offset)
        cum_offset += DWELL_MINUTES

    wf0, _ = _stop_window(stops[0])
    earliest_for_stop0 = wf0 - leg_durations[0]

    # Franja cómoda: desde 15 min antes de la salida óptima (sin salir antes que abra parada 1)
    # hasta la hora más tardía segura (redondeado a 5 min)
    win_from = max(6 * 60, earliest_for_stop0, chosen_dep_min - 15)
    win_from = max(not_before, int(win_from // 5) * 5)
    # Si ya no queda margen, dar una hora concreta sin inventar diez minutos extra.
    win_to = max(win_from, int((latest_feasible - 5) // 5) * 5)
    # Evitar franjas absurdamente anchas (> 60 min): acotar a máx 60 min desde win_from
    if win_to - win_from > 60:
        win_to = win_from + 60
    return win_from, win_to


def build_google_maps_leg_url(
    origin_coord: str,
    stops: list[dict],
    return_destination_coord: str = "",
    for_navigation: bool = False,
) -> str:
    """Build a direct Google Maps URL. When for_navigation=True, omits origin and sets dir_action=navigate so Google Maps shows 'Iniciar'."""
    if not stops:
        return ""
    coords = [f"{s['lat']:.6f},{s['lng']:.6f}" for s in stops]
    if return_destination_coord:
        waypoints = coords
        destination = return_destination_coord
    else:
        destination = coords[-1]
        waypoints = coords[:-1]
    params = {
        "api": "1",
        "destination": destination,
        "travelmode": "driving",
    }
    if not for_navigation and origin_coord:
        params["origin"] = origin_coord
    # Google Maps solo soporta dir_action=navigate de forma confiable con 1 destino (sin waypoints)
    if for_navigation and not waypoints:
        params["dir_action"] = "navigate"
    if waypoints:
        params["waypoints"] = "|".join(waypoints)
    return "https://www.google.com/maps/dir/?" + urllib.parse.urlencode(params, safe=",")


def _maps_search_url(stop: dict) -> str:
    address = stop.get("address_raw", "").strip()
    locality = stop.get("locality") or "Córdoba"
    query = f"{address}, {locality}, Argentina"
    return "https://www.google.com/maps/search/?" + urllib.parse.urlencode({"api": 1, "query": query})


def _split_into_real_shifts(
    origin_lat: float,
    origin_lng: float,
    ordered: list[dict],
    force_single_shift: bool = False,
    not_before: int = 0,
) -> list[list[dict]]:
    """Split ordered stops into separate real shifts (e.g. Mañana / Tarde / Noche) whenever there is a >45m forced idle gap."""
    if not ordered:
        return []
    if force_single_shift or len(ordered) == 1:
        return [ordered]

    shifts: list[list[dict]] = []
    current_shift: list[dict] = [ordered[0]]

    for nxt in ordered[1:]:
        # Check if appending `nxt` to `current_shift` forces a huge idle wait even with optimal departure
        candidate = current_shift + [nxt]
        leg_durs = []
        plat, plng = origin_lat, origin_lng
        for st in candidate:
            _, dm = _est_drive_min_haversine(plat, plng, st["lat"], st["lng"])
            leg_durs.append(dm)
            plat, plng = st["lat"], st["lng"]

        dep = _compute_optimal_departure(origin_lat, origin_lng, candidate, leg_durs)
        clock = max(not_before, dep)
        max_wait = 0
        for i, st in enumerate(candidate):
            wf, _ = _stop_window(st)
            arr = clock + leg_durs[i]
            wait = max(0, wf - arr)
            if wait > max_wait:
                max_wait = wait
            clock = max(arr, wf) + DWELL_MINUTES

        if max_wait > MAX_IDLE_GAP_MINUTES:
            shifts.append(current_shift)
            current_shift = [nxt]
        else:
            current_shift.append(nxt)

    if current_shift:
        shifts.append(current_shift)
    return shifts


def build_optimized_route(
    deliveries: list[dict],
    settings: dict,
    persist_order: bool = True,
    departure_time: str = "",
    use_live_osrm: bool = True,
    origin_override: dict | None = None,
    mobile_maps: bool = False,
    now: datetime | None = None,
) -> dict:
    base_lat = float(settings.get("origin_lat") or -31.4626313)
    base_lng = float(settings.get("origin_lng") or -64.1537029)
    base_address = settings.get("origin_address") or "Misswapas, Córdoba, Argentina"

    using_gps = False
    if origin_override and origin_override.get("lat") is not None and origin_override.get("lng") is not None:
        start_lat = float(origin_override["lat"])
        start_lng = float(origin_override["lng"])
        start_address = (origin_override.get("address") or "Mi ubicación actual (GPS)").strip()
        using_gps = True
    else:
        start_lat, start_lng, start_address = base_lat, base_lng, base_address

    active = [d for d in deliveries if d.get("status") in ("pendiente", "en_camino")]
    located = [d for d in active if d.get("lat") is not None and d.get("lng") is not None]
    unlocated = [
        {**d, "maps_search_url": _maps_search_url(d)}
        for d in active if d.get("lat") is None or d.get("lng") is None
    ]
    stops_per_leg = MOBILE_GMAPS_WAYPOINTS if mobile_maps else MAX_STOPS_PER_GMAPS_LEG

    ordered = _order_stops_time_aware(start_lat, start_lng, located)
    manual_dep_min = _parse_hhmm_to_min(departure_time)
    # Las consultas de la agenda siempre corresponden a una única fecha.
    now = now or now_cordoba()
    is_today = bool(ordered) and ordered[0].get("delivery_date") == now.date().isoformat()
    current_minute = now.hour * 60 + now.minute if is_today else 0
    not_before = current_minute

    # Split into real shifts when there's a big forced idle gap (unless user manually forced a single departure)
    shifts_raw = _split_into_real_shifts(
        start_lat,
        start_lng,
        ordered,
        force_single_shift=(manual_dep_min is not None),
        not_before=not_before,
    )

    enriched_stops: list[dict] = []
    approx_stops: list[dict] = []
    legs: list[dict] = []
    route_geometries: list[list[list[float]]] = []
    routing_provider = "estimated"

    global_order = 0
    total_km_all = 0.0
    total_active_minutes = 0
    first_departure = ""
    last_return = ""
    last_return_km = 0.0
    last_return_min = 0

    for shift_idx, shift_stops in enumerate(shifts_raw, start=1):
        # Salida 1 usa GPS actual si está activo; salidas posteriores salen desde la base (Misswapas).
        # El regreso siempre es a la base (Misswapas).
        s_origin_lat = start_lat if shift_idx == 1 else base_lat
        s_origin_lng = start_lng if shift_idx == 1 else base_lng
        s_origin_address = start_address if shift_idx == 1 else base_address
        s_origin_coord = f"{s_origin_lat:.6f},{s_origin_lng:.6f}"

        pts = [(s_origin_lat, s_origin_lng)] + [(s["lat"], s["lng"]) for s in shift_stops] + [(base_lat, base_lng)]
        osrm_data = _fetch_osrm_route(pts) if use_live_osrm else None

        if osrm_data and len(osrm_data["legs"]) == len(pts) - 1:
            routing_provider = "osrm"
            shift_leg_pairs = osrm_data["legs"]
            if osrm_data.get("geometry"):
                route_geometries.append(osrm_data["geometry"])
        else:
            shift_leg_pairs = []
            for a, b in zip(pts[:-1], pts[1:]):
                shift_leg_pairs.append(_est_drive_min_haversine(a[0], a[1], b[0], b[1]))

        stop_drive_mins = [pair[1] for pair in shift_leg_pairs[:-1]]
        shift_dep_min = _compute_optimal_departure(
            s_origin_lat,
            s_origin_lng,
            shift_stops,
            stop_drive_mins,
            manual_dep_min=manual_dep_min if shift_idx == 1 else None,
        )
        shift_dep_min = max(shift_dep_min, not_before)
        if manual_dep_min is not None:
            dep_win_from = dep_win_to = shift_dep_min
        else:
            dep_win_from, dep_win_to = _compute_departure_window(
                shift_stops, stop_drive_mins, shift_dep_min, not_before=not_before
            )
        dep_win_from_str = _min_to_hhmm(dep_win_from)
        dep_win_to_str = _min_to_hhmm(dep_win_to)
        if is_today and shift_dep_min == current_minute and dep_win_from == current_minute:
            departure_label = f"Salir ahora · {dep_win_from_str} hs"
        elif dep_win_from == dep_win_to:
            departure_label = f"Salir a las {dep_win_from_str} hs"
        else:
            departure_label = f"Salir entre {dep_win_from_str} y {dep_win_to_str} hs"

        cur_clock = shift_dep_min
        shift_km = 0.0
        shift_drive_total = 0
        shift_wait_total = 0
        shift_enriched: list[dict] = []

        for idx_in_shift, stop in enumerate(shift_stops):
            global_order += 1
            leg_km, drive_min = shift_leg_pairs[idx_in_shift]
            shift_km += leg_km
            shift_drive_total += drive_min

            arrival_min = cur_clock + drive_min
            win_from = _parse_hhmm_to_min(stop.get("time_from") or "")
            win_to = _parse_hhmm_to_min(stop.get("time_to") or "")
            if win_from is None and win_to is None and stop.get("time_slot") in ("manana", "siesta", "tarde", "noche"):
                win_from, win_to = _stop_window(stop)
            wait_min = 0
            eta_status = "en_horario"

            if win_from is not None and arrival_min < win_from:
                wait_min = win_from - arrival_min
                shift_wait_total += wait_min
                eta_status = "espera" if wait_min >= 10 else "en_horario"
                effective_arrival = win_from
            else:
                effective_arrival = arrival_min

            if win_to is not None and effective_arrival > win_to:
                eta_status = "tarde"

            cur_clock = effective_arrival + DWELL_MINUTES

            if persist_order and stop.get("id"):
                update_delivery(int(stop["id"]), {"route_order": global_order})

            enriched = dict(stop)
            enriched["route_order"] = global_order
            enriched["shift_number"] = shift_idx
            enriched["leg_km"] = leg_km
            enriched["drive_minutes"] = drive_min
            enriched["eta_time"] = _min_to_hhmm(effective_arrival)
            enriched["eta_day_offset"] = effective_arrival // 1440
            enriched["raw_arrival_time"] = _min_to_hhmm(arrival_min)
            enriched["wait_minutes"] = wait_min
            enriched["eta_status"] = eta_status
            enriched["is_approx"] = (stop.get("geocode_status") == "approx")
            enriched["slot_label"] = SLOT_LABELS.get(stop.get("time_slot") or "cualquiera", "Sin horario fijo")
            enriched["maps_single_url"] = (
                f"https://www.google.com/maps/dir/?api=1&destination={stop['lat']:.6f},{stop['lng']:.6f}&travelmode=driving&dir_action=navigate"
            )
            shift_enriched.append(enriched)
            enriched_stops.append(enriched)
            if enriched["is_approx"]:
                approx_stops.append(enriched)

        return_km, return_min = shift_leg_pairs[-1]
        shift_km_with_return = round(shift_km + return_km, 1)
        shift_return_min = cur_clock + return_min
        # La siguiente salida necesita que el repartidor haya vuelto a la base.
        not_before = shift_return_min
        shift_active_min = shift_drive_total + return_min + len(shift_enriched) * DWELL_MINUTES + shift_wait_total

        total_km_all += shift_km_with_return
        total_active_minutes += shift_active_min
        if shift_idx == 1:
            first_departure = _min_to_hhmm(shift_dep_min)
        last_return = _min_to_hhmm(shift_return_min)
        last_return_km = return_km
        last_return_min = return_min

        # El último enlace reserva el destino para regresar a la base.
        base_coord = f"{base_lat:.6f},{base_lng:.6f}"
        chunk_origin_coord = s_origin_coord
        chunk_origin_label = s_origin_address
        for i in range(0, len(shift_enriched), stops_per_leg):
            chunk = shift_enriched[i : i + stops_per_leg]
            is_last_chunk = (i + stops_per_leg) >= len(shift_enriched)
            sub_tag = f" · Parte {(i // stops_per_leg) + 1}" if len(shift_enriched) > stops_per_leg else ""
            shift_name = f"Salida {shift_idx}{sub_tag}" if len(shifts_raw) > 1 else f"Recorrido{sub_tag}"
            legs.append(
                {
                    "leg_number": len(legs) + 1,
                    "shift_number": shift_idx,
                    "label": f"{shift_name} (Paradas {chunk[0]['route_order']} a {chunk[-1]['route_order']})",
                    "origin_label": chunk_origin_label,
                    "departure_time": _min_to_hhmm(shift_dep_min) if i == 0 else chunk[0]["eta_time"],
                    "departure_window_from": dep_win_from_str if i == 0 else chunk[0]["eta_time"],
                    "departure_window_to": dep_win_to_str if i == 0 else chunk[0]["eta_time"],
                    "departure_window_label": departure_label if i == 0 else f"Continuar aprox. {chunk[0]['eta_time']} hs",
                    "last_delivery_time": chunk[-1]["eta_time"],
                    "return_time": _min_to_hhmm(shift_return_min),
                    "return_day_offset": shift_return_min // 1440,
                    "return_km": return_km if is_last_chunk else 0.0,
                    "return_drive_minutes": return_min if is_last_chunk else 0,
                    "includes_return_to_base": is_last_chunk,
                    "duration_minutes": shift_active_min,
                    "duration_label": _fmt_duration(shift_active_min),
                    "km": shift_km_with_return,
                    "stop_count": len(chunk),
                    "eta_start": chunk[0]["eta_time"],
                    "eta_end": chunk[-1]["eta_time"],
                    "google_maps_url": build_google_maps_leg_url(
                        chunk_origin_coord,
                        chunk,
                        return_destination_coord=base_coord if is_last_chunk else "",
                        for_navigation=True,
                    ),
                    "stops": chunk,
                }
            )
            last_s = chunk[-1]
            chunk_origin_coord = f"{last_s['lat']:.6f},{last_s['lng']:.6f}"
            chunk_origin_label = last_s["address_raw"]

    return {
        "origin": {
            "address": start_address,
            "lat": start_lat,
            "lng": start_lng,
            "is_gps": using_gps,
        },
        "base": {
            "address": base_address,
            "lat": base_lat,
            "lng": base_lng,
        },
        "routing_provider": routing_provider,
        "shift_count": len(shifts_raw),
        "suggested_departure": first_departure or "09:00",
        "estimated_end_time": enriched_stops[-1]["eta_time"] if enriched_stops else "09:00",
        "estimated_return_time": last_return or "09:00",
        "return_km": last_return_km,
        "return_drive_minutes": last_return_min,
        "total_stops": len(enriched_stops),
        "late_count": sum(s["eta_status"] == "tarde" for s in enriched_stops),
        "approx_count": len(approx_stops),
        "approx_stops": approx_stops,
        "unlocated_count": len(unlocated),
        "unlocated_stops": unlocated,
        "total_km": round(total_km_all, 1),
        "estimated_minutes": total_active_minutes,
        "estimated_duration_label": _fmt_duration(total_active_minutes),
        "geometries": route_geometries,
        "ordered_stops": enriched_stops,
        "legs": legs,
    }
