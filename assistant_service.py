import json
import re
import urllib.request
from datetime import datetime, timedelta

from db import (
    TZ,
    create_delivery,
    get_delivery,
    list_deliveries,
    today_cordoba,
    update_delivery,
)
from routing_service import build_optimized_route, geocode_address
from voice_parser import infer_time_slot, parse_deliveries_heuristic


def _tomorrow_cordoba(base_date: str) -> str:
    try:
        dt = datetime.strptime(base_date, "%Y-%m-%d")
        return (dt + timedelta(days=1)).strftime("%Y-%m-%d")
    except Exception:
        return (datetime.now(TZ) + timedelta(days=1)).strftime("%Y-%m-%d")


def _find_matching_delivery(deliveries: list[dict], ref_text: str) -> dict | None:
    low = (ref_text or "").lower().strip()
    if not low:
        return None

    # 1. Por número de parada ("parada 3", "#3", "la 3")
    m_num = re.search(r"(?:parada|n[uú]mero|#|la)\s*(\d{1,3})\b", low)
    if m_num:
        target_order = int(m_num.group(1))
        for d in deliveries:
            if int(d.get("route_order") or 0) == target_order:
                return d

    # 2. Por nombre de cliente o dirección/calle
    best = None
    best_score = 0
    stop_words = {"cancelo", "canceló", "cancela", "cancelá", "cancelar", "entregado", "entregada", "entregue", "entregué", "marcar", "como", "parada", "cliente", "pedido", "entrega", "recorrido", "hoy", "mañana", "tarde", "siesta", "calle", "av", "avenida", "bv", "de", "la", "el", "los", "las", "en", "a", "por", "para"}
    tokens = [t for t in re.findall(r"[a-záéíóúñ0-9]{3,}", low) if t not in stop_words]

    for d in deliveries:
        hay = f"{d.get('customer_name', '')} {d.get('address_raw', '')} {d.get('locality', '')} {d.get('facebook_profile', '')}".lower()
        score = 0
        for tok in tokens:
            if tok in hay:
                score += 2 if tok.isdigit() else 1
        if score > best_score:
            best_score = score
            best = d

    return best if best_score > 0 else None


def _heuristic_plan(text: str, deliveries: list[dict], date_str: str) -> list[dict]:
    low = (text or "").lower().strip()
    actions: list[dict] = []

    if any(w in low for w in ("cancel", "anul", "sacar", "saca ", "sacá ", "bajar", "no recibe", "no esta", "no está")):
        match = _find_matching_delivery(deliveries, text)
        if match:
            actions.append({"type": "cancel", "delivery_id": match["id"]})
            return actions

    if any(w in low for w in ("ya entreg", "entregad", "listo ", "complet")):
        match = _find_matching_delivery(deliveries, text)
        if match:
            actions.append({"type": "deliver", "delivery_id": match["id"]})
            return actions

    if any(w in low for w in ("reabrir", "volver a pendiente", "no se pudo entregar")):
        match = _find_matching_delivery(deliveries, text)
        if match:
            actions.append({"type": "reopen", "delivery_id": match["id"]})
            return actions

    if any(w in low for w in ("pasá", "pasa ", "reprogram", "mové", "move ")) and ("mañana" in low or "manana" in low):
        match = _find_matching_delivery(deliveries, text)
        if match:
            actions.append({"type": "reschedule", "delivery_id": match["id"], "delivery_date": _tomorrow_cordoba(date_str)})
            return actions

    if any(w in low for w in ("agreg", "sumá", "suma ", "nueva entrega", "nuevo pedido")):
        parsed = parse_deliveries_heuristic(text, default_date=date_str)
        for p in parsed:
            actions.append({"type": "add", "delivery": p})
        if actions:
            return actions

    if any(w in low for w in ("rearm", "recalcul", "optimiz", "actualiz", "enlace", "link", "maps", "mapa", "recorrido", "ruta")):
        actions.append({"type": "recalculate"})
        return actions

    # Si dictó o pegó directamente una o varias direcciones (sin decir "agregá"), crearlas automáticamente
    if re.search(r"\b(?:av\.?|avenida|bv\.?|boulevard|calle|ruta|pasaje)\s+[a-záéíóúñ]+|\b[a-záéíóúñ]{3,}\s+\d{2,5}\b", low):
        parsed = parse_deliveries_heuristic(text, default_date=date_str)
        for p in parsed:
            actions.append({"type": "add", "delivery": p})
        if actions:
            return actions

    return actions


def _ai_plan(text: str, deliveries: list[dict], date_str: str, settings: dict) -> tuple[list[dict] | None, str]:
    api_key = (settings.get("ai_api_key") or "").strip()
    if not api_key:
        return None, ""
    provider = (settings.get("ai_provider") or "gemini").lower()
    compact = [
        {
            "id": d["id"],
            "parada": d.get("route_order") or 0,
            "cliente": d.get("customer_name") or "",
            "direccion": d.get("address_raw") or "",
            "localidad": d.get("locality") or "Córdoba",
            "desde": d.get("time_from") or "",
            "hasta": d.get("time_to") or "",
            "franja": d.get("time_slot") or "cualquiera",
            "estado": d.get("status") or "pendiente",
            "monto": d.get("amount_ars") or 0,
            "pago": d.get("payment_status") or "contra_entrega",
        }
        for d in deliveries
    ]
    tomorrow = _tomorrow_cordoba(date_str)
    system_prompt = (
        "Sos el asistente operativo de Ariel Repartos en Córdoba Capital y Gran Córdoba. "
        f"Fecha activa del recorrido: {date_str} (mañana es {tomorrow}).\n"
        "A partir de la lista de entregas actuales y la orden del repartidor, devolvé SOLO JSON válido con acciones concretas:\n"
        '{"reply_note":"resumen corto opcional","actions":[...]}\n'
        "Tipos de acción permitidos:\n"
        '- {"type":"cancel","delivery_id":123}\n'
        '- {"type":"deliver","delivery_id":123}\n'
        '- {"type":"reopen","delivery_id":123}\n'
        '- {"type":"reschedule","delivery_id":123,"time_from":"HH:MM","time_to":"HH:MM","time_slot":"manana|siesta|tarde|noche|cualquiera","delivery_date":"YYYY-MM-DD"}\n'
        '- {"type":"update_address","delivery_id":123,"address_raw":"calle y altura","locality":"Córdoba"}\n'
        '- {"type":"update_amount","delivery_id":123,"amount_ars":35000,"payment_status":"contra_entrega|transferencia|pagado"}\n'
        '- {"type":"add","delivery":{"delivery_date":"YYYY-MM-DD","address_raw":"","locality":"Córdoba","time_from":"","time_to":"","time_slot":"cualquiera","customer_name":"","customer_phone":"","facebook_profile":"","product_summary":"","amount_ars":0,"payment_status":"contra_entrega","notes":""}}\n'
        '- {"type":"recalculate"}\n'
        "Reglas clave:\n"
        "- Si el repartidor dicta o pega una o varias direcciones nuevas (o un chat completo de venta) aunque no diga la palabra 'agregá', devolvé acción(es) 'add'.\n"
        "- Si pide los links/enlaces de Google Maps, el mapa o rearmar la ruta, devolvé 'recalculate'.\n"
        "- Usá siempre el id exacto de la lista para modificar/cancelar/entregar. Si solo pregunta algo sin modificar, devolvé actions vacío y respondé en reply_note."
    )
    user_prompt = f"Entregas actuales:\n{json.dumps(compact, ensure_ascii=False)}\n\nMensaje del repartidor:\n{text}"

    try:
        if provider == "openai":
            model = (settings.get("ai_model") or "gpt-4o-mini").strip()
            if "gemini" in model.lower():
                model = "gpt-4o-mini"
            payload = {
                "model": model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.1,
            }
            req = urllib.request.Request(
                "https://api.openai.com/v1/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            parsed = json.loads(body["choices"][0]["message"]["content"])
            return parsed.get("actions") if isinstance(parsed.get("actions"), list) else [], (parsed.get("reply_note") or "").strip()

        model = (settings.get("ai_model") or "gemini-2.5-flash").strip()
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{"parts": [{"text": system_prompt + "\n\n" + user_prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        parsed = json.loads(body["candidates"][0]["content"]["parts"][0]["text"])
        return parsed.get("actions") if isinstance(parsed.get("actions"), list) else [], (parsed.get("reply_note") or "").strip()
    except Exception:
        return None, ""


def execute_assistant_command(
    text: str,
    date_str: str,
    settings: dict,
    departure_time: str = "",
    origin_override: dict | None = None,
) -> dict:
    target_date = (date_str or today_cordoba()).strip()
    deliveries = list_deliveries(target_date)

    actions, ai_note = _ai_plan(text, deliveries, target_date, settings)
    engine = (settings.get("ai_provider") or "gemini").lower() if actions is not None else "heuristic"
    if actions is None:
        actions = _heuristic_plan(text, deliveries, target_date)

    summary_lines: list[str] = []
    actions_done: list[dict] = []
    gmaps_key = settings.get("google_maps_api_key") or ""

    for act in actions:
        atype = (act.get("type") or "").strip().lower()
        did = act.get("delivery_id")

        if atype == "cancel" and did:
            item = get_delivery(int(did))
            if item:
                update_delivery(int(did), {"status": "cancelado", "route_order": 0})
                label = item.get("customer_name") or item.get("address_raw")
                summary_lines.append(f"Cancelé: {label} ({item.get('address_raw')}).")
                actions_done.append({"type": "cancel", "id": int(did)})

        elif atype == "deliver" and did:
            item = get_delivery(int(did))
            if item:
                update_delivery(int(did), {"status": "entregado"})
                label = item.get("customer_name") or item.get("address_raw")
                summary_lines.append(f"Marqué como entregada: {label} ({item.get('address_raw')}).")
                actions_done.append({"type": "deliver", "id": int(did)})

        elif atype == "reopen" and did:
            item = get_delivery(int(did))
            if item:
                update_delivery(int(did), {"status": "pendiente", "route_order": 0})
                summary_lines.append(f"Volví a pendiente: {item.get('address_raw')}.")
                actions_done.append({"type": "reopen", "id": int(did)})

        elif atype == "reschedule" and did:
            item = get_delivery(int(did))
            if item:
                patch = {}
                if act.get("time_from"):
                    patch["time_from"] = act["time_from"]
                if act.get("time_to"):
                    patch["time_to"] = act["time_to"]
                if act.get("delivery_date"):
                    patch["delivery_date"] = act["delivery_date"]
                    patch["route_order"] = 0
                tf = patch.get("time_from", item.get("time_from") or "")
                tt = patch.get("time_to", item.get("time_to") or "")
                patch["time_slot"] = act.get("time_slot") or infer_time_slot(tf, tt, text)
                update_delivery(int(did), patch)
                where = f"fecha {patch['delivery_date']}" if "delivery_date" in patch else f"horario {tf}-{tt or patch['time_slot']}"
                summary_lines.append(f"Reprogramé {item.get('address_raw')} ({where}).")
                actions_done.append({"type": "reschedule", "id": int(did)})

        elif atype == "update_address" and did and act.get("address_raw"):
            item = get_delivery(int(did))
            if item:
                new_addr = act["address_raw"].strip()
                new_loc = (act.get("locality") or item.get("locality") or "Córdoba").strip()
                geo = geocode_address(new_addr, new_loc, google_api_key=gmaps_key)
                update_delivery(
                    int(did),
                    {
                        "address_raw": new_addr,
                        "locality": geo["locality"] if geo["status"] in ("ok", "approx") else new_loc,
                        "address_normalized": geo["formatted_address"],
                        "lat": geo["lat"],
                        "lng": geo["lng"],
                        "geocode_status": geo["status"],
                    },
                )
                note_approx = " (solo dirección más cercana)" if geo["status"] == "approx" else ""
                summary_lines.append(f"Actualicé dirección a {new_addr}{note_approx}.")
                actions_done.append({"type": "update_address", "id": int(did)})

        elif atype == "update_amount" and did:
            item = get_delivery(int(did))
            if item:
                patch = {}
                if act.get("amount_ars") is not None:
                    patch["amount_ars"] = int(act["amount_ars"])
                if act.get("payment_status"):
                    patch["payment_status"] = act["payment_status"]
                if patch:
                    update_delivery(int(did), patch)
                    summary_lines.append(f"Actualicé cobro de {item.get('address_raw')}.")
                    actions_done.append({"type": "update_amount", "id": int(did)})

        elif atype == "add" and isinstance(act.get("delivery"), dict):
            d_in = dict(act["delivery"])
            addr = (d_in.get("address_raw") or "").strip()
            if addr:
                loc = (d_in.get("locality") or "Córdoba").strip()
                geo = geocode_address(addr, loc, google_api_key=gmaps_key)
                d_in["delivery_date"] = d_in.get("delivery_date") or target_date
                d_in["locality"] = geo["locality"] if geo["status"] in ("ok", "approx") else loc
                d_in["address_normalized"] = geo["formatted_address"]
                d_in["lat"] = geo["lat"]
                d_in["lng"] = geo["lng"]
                d_in["geocode_status"] = geo["status"]
                d_in["source"] = "chat_operativo"
                created = create_delivery(d_in)
                summary_lines.append(f"Agregué nueva parada: {created['address_raw']}.")
                actions_done.append({"type": "add", "id": created["id"]})

        elif atype == "recalculate":
            summary_lines.append("Recalculé el recorrido optimizado.")
            actions_done.append({"type": "recalculate"})

    refreshed = list_deliveries(target_date)
    route = build_optimized_route(
        refreshed,
        settings,
        persist_order=True,
        departure_time=departure_time,
        origin_override=origin_override,
    )

    if actions_done:
        summary_lines.append(
            f"Recorrido actualizado: {route['total_stops']} parada(s) pendiente(s) en {route.get('shift_count', 1)} salida(s) · "
            f"Duración real: {route.get('estimated_duration_label', '')} · ~{route['total_km']} km."
        )
        reply = "\n".join(summary_lines)
    elif ai_note:
        reply = ai_note
    else:
        reply = (
            "Podés decirme o escribirme lo que necesites:\n"
            "- Agregar: 'Av. Colón 2450 de 14 a 16, cliente Juan, cobra 35 mil'\n"
            "- Cancelar: 'Canceló Juan Pérez' o 'Cancelá parada 2'\n"
            "- Entregar: 'Ya entregué la parada 1'\n"
            "- Reprogramar: 'Cambiá Bedoya 650 de 16 a 18'\n"
            "- Mapa: 'Dame los links de Google Maps' o 'Rearmá el recorrido'"
        )

    wants_links = bool(actions_done) or any(
        w in (text or "").lower() for w in ("map", "link", "enlace", "ruta", "recorrido", "salida")
    )

    return {
        "ok": True,
        "engine": engine,
        "reply": reply,
        "actions_done": actions_done,
        "show_route_links": wants_links and bool(route.get("legs")),
        "route": route,
    }


def looks_like_route_command(text: str) -> bool:
    low = (text or "").lower()
    return any(
        k in low
        for k in (
            "cancel",
            "anul",
            "entregad",
            "ya entreg",
            "reprogram",
            "cambiá el horario",
            "cambia el horario",
            "cambiá la dirección",
            "cambia la direccion",
            "rearm",
            "recalcul",
            "parada ",
        )
    )
