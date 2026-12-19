import json
import re
import unicodedata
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
from voice_parser import (
    _extract_amount,
    _extract_time_window,
    infer_time_slot,
    parse_deliveries_heuristic,
)

SPOKEN_NUMBERS = {
    "uno": 1, "una": 1, "primero": 1, "primera": 1, "1ro": 1, "1ra": 1,
    "dos": 2, "segundo": 2, "segunda": 2, "2do": 2, "2da": 2,
    "tres": 3, "tercero": 3, "tercera": 3, "3ro": 3, "3ra": 3,
    "cuatro": 4, "cuarto": 4, "cuarta": 4, "4to": 4, "4ta": 4,
    "cinco": 5, "quinto": 5, "quinta": 5,
    "seis": 6, "sexto": 6, "sexta": 6,
    "siete": 7, "septimo": 7, "séptimo": 7, "septima": 7, "séptima": 7,
    "ocho": 8, "octavo": 8, "octava": 8,
    "nueve": 9, "noveno": 9, "novena": 9,
    "diez": 10, "decimo": 10, "décimo": 10, "decima": 10, "décima": 10,
}


def _strip_accents(text: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFD", text or "")
        if unicodedata.category(ch) != "Mn"
    )


def _norm(text: str) -> str:
    return _strip_accents((text or "").lower()).strip()


def _safe_int(val, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return int(val)
    digits = re.sub(r"[^\d]", "", str(val))
    return int(digits) if digits else default


def _tomorrow_cordoba(base_date: str) -> str:
    try:
        dt = datetime.strptime(base_date, "%Y-%m-%d")
        return (dt + timedelta(days=1)).strftime("%Y-%m-%d")
    except Exception:
        return (datetime.now(TZ) + timedelta(days=1)).strftime("%Y-%m-%d")


def _extract_target_number(low_norm: str) -> int | None:
    m_num = re.search(r"(?:parada|numero|nro|#|pedido|entrega|la|el)\s*(\d{1,3})\b", low_norm)
    if m_num:
        return int(m_num.group(1))
    for word, num in SPOKEN_NUMBERS.items():
        if re.search(rf"(?:parada|numero|nro|pedido|entrega|la|el)\s+{re.escape(_norm(word))}\b", low_norm):
            return num
    return None


def _find_matching_delivery(
    deliveries: list[dict],
    ref_text: str,
    prefer_statuses: tuple[str, ...] = ("pendiente", "en_camino"),
) -> dict | None:
    low_norm = _norm(ref_text)
    if not low_norm or not deliveries:
        return None

    preferred = [d for d in deliveries if d.get("status") in prefer_statuses]
    others = [d for d in deliveries if d.get("status") not in prefer_statuses]
    ordered_pools = [preferred, others] if preferred else [deliveries]

    # 1. Por número de parada ("parada 3", "#3", "la 3", "la primera", "pedido dos")
    target_order = _extract_target_number(low_norm)
    if target_order is not None and target_order > 0:
        for pool in ordered_pools:
            for d in pool:
                if int(d.get("route_order") or 0) == target_order:
                    return d
        # Fallback: índice 1-based dentro del pool preferido si todavía no se calculó route_order
        for pool in ordered_pools:
            if 1 <= target_order <= len(pool):
                return pool[target_order - 1]

    # 2. Por nombre de cliente, calle/altura, localidad o perfil FB
    stop_words = {
        "cancelo", "cancela", "cancelar", "anulo", "anula", "anular", "sacar", "saca", "bajar", "baja",
        "entregado", "entregada", "entregue", "entrego", "entregar", "marcar", "marca", "como", "listo",
        "lista", "completado", "completada", "parada", "cliente", "pedido", "entrega", "recorrido",
        "hoy", "manana", "tarde", "siesta", "noche", "calle", "av", "avenida", "bv", "boulevard",
        "de", "la", "el", "los", "las", "en", "a", "al", "por", "para", "del", "con", "que", "ya",
        "cambia", "cambiar", "reprograma", "reprogramar", "pasa", "pasar", "move", "mover",
        "horario", "hora", "horas", "hs", "entre", "desde", "hasta", "pago", "pagado", "cobrar",
        "cobra", "monto", "pesos", "mil", "reabrir", "volver", "pendiente", "reactivar",
    }
    tokens = [t for t in re.findall(r"[a-z0-9]{2,}", low_norm) if t not in stop_words]
    if not tokens:
        return None

    for pool in ordered_pools:
        best = None
        best_score = 0
        for d in pool:
            hay = _norm(
                f"{d.get('customer_name', '')} {d.get('address_raw', '')} "
                f"{d.get('locality', '')} {d.get('facebook_profile', '')} {d.get('customer_phone', '')}"
            )
            score = 0
            for tok in tokens:
                if tok in hay:
                    score += 3 if tok.isdigit() else 2
            if score > best_score:
                best_score = score
                best = d
        if best and best_score >= 2:
            return best

    return None


def _is_maps_request(low_norm: str) -> bool:
    """Pedidos directos, incluso con puntuación y variantes del dictado en Android."""
    words = set(re.findall(r"\w+", low_norm))
    map_words = {"link", "links", "enlace", "enlaces", "mapa", "mapas", "map", "maps"}
    # Los pedidos combinados con altas o cambios siguen el flujo normal.
    allowed = set((
        "hola por favor porfa gracias me podes podrias quiero necesito dame darme das "
        "pasa pasame pasarme pasas manda mandame mandarme mandas envia enviame enviar "
        "mostra mostrame abri abrime compartime generame traeme ver los las el un la de del "
        "para en mi google recorrido ruta paradas entregas pendientes hoy todos todas"
    ).split())
    return bool(words & map_words) and words <= (allowed | map_words)


def _is_status_request(low_norm: str) -> bool:
    """Consultas habituales que se pueden contestar con los datos de la agenda."""
    words = " ".join(re.findall(r"\w+", low_norm))
    return bool(re.fullmatch(
        r"(?:(?:dame|mostrame) (?:el |un )?)?(?:resumen|estado)(?: de hoy| del recorrido)?"
        r"|(?:cual es |decime )?(?:la |mi )?(?:proxima|siguiente|primera) parada"
        r"|(?:a que hora salgo|cuando salgo|cuanto dura el recorrido)(?: hoy)?"
        r"|cuanto (?:tengo (?:que |para )?|me falta )?cobrar(?: hoy)?"
        r"|cuant[oa]s (?:pedidos|entregas|paradas)(?: (?:tengo|quedan|faltan|hay|pendientes|cancelad[ao]s|entregad[ao]s|hoy))*",
        words,
    ))


def _date_label(date_str: str) -> str:
    return "/".join(reversed(date_str.split("-")))


def _maps_answer(route: dict, date_str: str) -> str:
    date_label = _date_label(date_str)
    stops = route["total_stops"]
    missing = route["unlocated_count"]
    if not stops and not missing:
        return f"No hay entregas pendientes para el {date_label}. Revisá la fecha o cargá una entrega para ver los enlaces de Google Maps."
    lines = [f"Google Maps · {date_label}"]
    if stops:
        legs = len(route["legs"])
        stop_label = "1 parada" if stops == 1 else f"{stops} paradas"
        leg_label = "1 tramo" if legs == 1 else f"{legs} tramos"
        lines.append(f"{stop_label} en {leg_label}. Podés abrir cada tramo o ir a una parada.")
    if missing:
        lines.append("Hay direcciones sin ubicar. Buscalas en Maps y revisalas antes de sumarlas al recorrido.")
    return "\n".join(lines)


def _build_status_answer(low_norm: str, deliveries: list[dict], route: dict, date_str: str) -> str:
    is_today = date_str == today_cordoba()
    pending = [d for d in deliveries if d.get("status") in ("pendiente", "en_camino")]
    delivered = [d for d in deliveries if d.get("status") == "entregado"]
    cancelled = [d for d in deliveries if d.get("status") == "cancelado"]
    to_collect = sum(
        int(d.get("amount_ars") or 0)
        for d in pending
        if d.get("payment_status") != "pagado"
    )
    collected = sum(
        int(d.get("amount_ars") or 0)
        for d in delivered
    )

    if any(w in low_norm for w in ("proxima", "siguiente", "primera parada", "donde voy", "a donde")):
        stops = route.get("ordered_stops") or []
        if stops:
            s = stops[0]
            eta = f" · Llegada aprox: {s['eta_time']} hs" if s.get("eta_time") else ""
            cli = f" ({s['customer_name']})" if s.get("customer_name") else ""
            cob = f" · Cobrar ${int(s.get('amount_ars') or 0):,}".replace(",", ".") if s.get("amount_ars") and s.get("payment_status") != "pagado" else ""
            return f"Tu próxima parada es #{s['route_order']}: {s['address_raw']}{cli}{eta}{cob}."
        if pending:
            p = pending[0]
            return f"Tenés {len(pending)} entrega(s) pendiente(s). La primera cargada es {p['address_raw']} ({p.get('customer_name') or 'sin nombre'})."
        day = "hoy" if is_today else f"el {_date_label(date_str)}"
        return f"No tenés entregas pendientes para {day}."

    if any(w in low_norm for w in ("cobrar", "plata", "dinero", "monto", "recaud", "efectivo", "total")):
        fmt_pend = f"${to_collect:,}".replace(",", ".")
        fmt_col = f"${collected:,}".replace(",", ".")
        return (
            f"Tenés {fmt_pend} pendientes a cobrar en {len(pending)} entrega(s) activa(s). "
            f"Ya entregadas: {len(delivered)} ({fmt_col}). Canceladas: {len(cancelled)}."
        )

    if any(w in low_norm for w in ("a que hora", "hora de salida", "cuando salgo", "cuanto dura", "regreso", "vuelta")):
        legs = route.get("legs") or []
        if not legs:
            return "No hay paradas ubicadas para calcular horarios todavía."
        lines = [f"Tenés {route['shift_count']} salida(s) · Duración estimada de {route.get('estimated_duration_label', '')} (~{route.get('total_km', 0)} km)."]
        for shift in range(1, route["shift_count"] + 1):
            parts = [leg for leg in legs if leg["shift_number"] == shift]
            lines.append(
                f"- Salida {shift} · {parts[0]['departure_window_label']} · "
                f"Última entrega {parts[-1]['last_delivery_time']} hs · Fin en base {parts[-1]['return_time']} hs"
            )
        return "\n".join(lines)

    # Resumen general
    fmt_pend = f"${to_collect:,}".replace(",", ".")
    title = "Resumen de hoy" if is_today else f"Resumen del {_date_label(date_str)}"
    lines = [
        f"{title} · {len(pending)} pendiente(s), {len(delivered)} entregada(s), {len(cancelled)} cancelada(s).",
        f"Pendiente a cobrar: {fmt_pend}.",
    ]
    if route.get("legs"):
        lines.append(
            f"Recorrido: {route.get('shift_count', 1)} salida(s) · {route.get('estimated_duration_label', '')} aprox. · ~{route.get('total_km', 0)} km."
        )
    if pending:
        preview = ", ".join(
            f"#{d['route_order'] or (i + 1)} {d['address_raw']}" for i, d in enumerate(pending[:5])
        )
        more = f" (+{len(pending) - 5} más)" if len(pending) > 5 else ""
        lines.append(f"Pendientes: {preview}{more}.")
    return "\n".join(lines)


def _heuristic_plan(text: str, deliveries: list[dict], date_str: str) -> list[dict]:
    low_norm = _norm(text)
    actions: list[dict] = []
    if not low_norm:
        return actions

    # 1. Reabrir / volver a pendiente
    if any(w in low_norm for w in ("reabrir", "volver a pendiente", "reactivar", "no se cancelo", "deshacer")):
        match = _find_matching_delivery(deliveries, text, prefer_statuses=("cancelado", "entregado"))
        if match:
            actions.append({"type": "reopen", "delivery_id": match["id"]})
            return actions

    # 2. Cancelar pedido
    if any(w in low_norm for w in ("cancel", "anul", "sacar ", "saca ", "bajar ", "no recibe", "no esta", "no va a estar")):
        match = _find_matching_delivery(deliveries, text, prefer_statuses=("pendiente", "en_camino"))
        if match:
            actions.append({"type": "cancel", "delivery_id": match["id"]})
            return actions

    # 3. Marcar entregado
    if any(w in low_norm for w in ("ya entreg", "entregue", "entregad", "entrego ", "completad", "listo parada", "parada lista", "ya esta entreg")):
        match = _find_matching_delivery(deliveries, text, prefer_statuses=("pendiente", "en_camino"))
        if match:
            actions.append({"type": "deliver", "delivery_id": match["id"]})
            return actions
    if re.search(r"\b(listo|entregado|entregada)\b", low_norm):
        match = _find_matching_delivery(deliveries, text, prefer_statuses=("pendiente", "en_camino"))
        if match:
            actions.append({"type": "deliver", "delivery_id": match["id"]})
            return actions

    # 4. Reprogramar fecha u horario (ANTES de fallback de agregar dirección para no duplicar)
    is_reschedule_intent = any(
        w in low_norm
        for w in ("cambia", "reprogram", "pasa ", "pasar ", "move ", "mover ", "nuevo horario", "cambio de horario", "posterga")
    )
    if is_reschedule_intent:
        match = _find_matching_delivery(deliveries, text, prefer_statuses=("pendiente", "en_camino"))
        if match:
            act: dict = {"type": "reschedule", "delivery_id": match["id"]}
            if "para manana" in low_norm or "a manana" in low_norm or ("manana" in low_norm and not any(x in low_norm for x in ("a la manana", "por la manana", "de manana", "a la mañana"))):
                act["delivery_date"] = _tomorrow_cordoba(date_str)
            tf, tt, slot = _extract_time_window(text)
            if tf:
                act["time_from"] = tf
            if tt:
                act["time_to"] = tt
            if tf or tt or slot != "cualquiera":
                act["time_slot"] = slot
            if "delivery_date" in act or "time_from" in act or "time_to" in act or "time_slot" in act:
                actions.append(act)
                return actions

    # 5. Actualizar pago / monto
    if any(w in low_norm for w in ("ya pago", "pagado", "transferencia", "cambio el monto", "cambia el monto", "nuevo monto", "actualiza el monto")):
        match = _find_matching_delivery(deliveries, text, prefer_statuses=("pendiente", "en_camino"))
        if match:
            amt, pay_st = _extract_amount(text)
            act = {"type": "update_amount", "delivery_id": match["id"]}
            if amt > 0:
                act["amount_ars"] = amt
            if "ya pago" in low_norm or "pagado" in low_norm:
                act["payment_status"] = "pagado"
            elif "transferencia" in low_norm:
                act["payment_status"] = "transferencia"
            elif pay_st:
                act["payment_status"] = pay_st
            actions.append(act)
            return actions

    # 6. Preguntas informativas / resumen (no modificar nada)
    if any(
        w in low_norm
        for w in (
            "cuanto", "cuantos", "cuantas", "resumen", "estado", "proxima", "siguiente",
            "que pedidos", "que entregas", "a que hora", "hora de salida", "cuando salgo",
            "cuanto dura", "falta", "faltan", "quedan",
        )
    ) and not any(w in low_norm for w in ("agreg", "suma ", "cancel", "entregue", "rearm", "link", "map")):
        actions.append({"type": "query"})
        return actions

    # 7. Agregar pedido explícito
    if any(w in low_norm for w in ("agreg", "suma ", "sumar", "nueva entrega", "nuevo pedido", "carga ", "cargar ")):
        parsed = parse_deliveries_heuristic(text, default_date=date_str)
        for p in parsed:
            actions.append({"type": "add", "delivery": p})
        if actions:
            return actions

    # 8. Pedir links de Google Maps / rearmar recorrido
    if any(w in low_norm for w in ("rearm", "recalcul", "optimiz", "actualiz", "enlace", "link", "maps", "mapa", "recorrido", "ruta")):
        actions.append({"type": "recalculate"})
        return actions

    # 9. Si dictó o pegó directamente una o varias direcciones (sin decir "agregá"), crearlas automáticamente
    if re.search(r"\b(?:av\.?|avenida|bv\.?|boulevard|calle|ruta|pasaje)\s+[a-z]+|\b[a-z]{3,}\s+\d{2,5}\b", low_norm):
        parsed = parse_deliveries_heuristic(text, default_date=date_str)
        for p in parsed:
            actions.append({"type": "add", "delivery": p})
        if actions:
            return actions

    return actions


def _ai_plan(
    text: str,
    deliveries: list[dict],
    date_str: str,
    settings: dict,
    route_preview: dict | None = None,
    history: list[dict] | None = None,
) -> tuple[list[dict] | None, str]:
    api_key = (settings.get("ai_api_key") or "").strip()
    if not api_key:
        return None, ""
    provider = (settings.get("ai_provider") or "gemini").lower()

    pending_idx = 0
    compact = []
    for d in deliveries:
        if d.get("status") in ("pendiente", "en_camino"):
            pending_idx += 1
        compact.append(
            {
                "id": d["id"],
                "parada": d.get("route_order") or (pending_idx if d.get("status") in ("pendiente", "en_camino") else 0),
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
        )

    pending_count = sum(1 for d in deliveries if d.get("status") in ("pendiente", "en_camino"))
    delivered_count = sum(1 for d in deliveries if d.get("status") == "entregado")
    cancelled_count = sum(1 for d in deliveries if d.get("status") == "cancelado")
    to_collect = sum(
        int(d.get("amount_ars") or 0)
        for d in deliveries
        if d.get("status") in ("pendiente", "en_camino") and d.get("payment_status") != "pagado"
    )

    route_ctx = {}
    if route_preview:
        route_ctx = {
            "salidas": route_preview.get("shift_count", 0),
            "duracion_real": route_preview.get("estimated_duration_label", ""),
            "km_totales": route_preview.get("total_km", 0),
            "tramos": [
                {
                    "label": leg.get("label"),
                    "ventana_salida": leg.get("departure_window_label"),
                    "ultima_entrega": leg.get("last_delivery_time"),
                    "regreso_base": leg.get("return_time"),
                }
                for leg in (route_preview.get("legs") or [])
            ],
        }

    tomorrow = _tomorrow_cordoba(date_str)
    system_prompt = (
        "Sos el asistente operativo de Ariel Repartos en Córdoba Capital y Gran Córdoba. "
        f"Fecha activa del recorrido: {date_str} (mañana es {tomorrow}).\n"
        "Respondé SIEMPRE con un único objeto JSON válido:\n"
        '{"reply_note":"respuesta breve y clara en español argentino","actions":[...]}\n'
        "Tipos de acción permitidos:\n"
        '- {"type":"cancel","delivery_id":123}\n'
        '- {"type":"deliver","delivery_id":123}\n'
        '- {"type":"reopen","delivery_id":123}\n'
        '- {"type":"reschedule","delivery_id":123,"time_from":"HH:MM","time_to":"HH:MM","time_slot":"manana|siesta|tarde|noche|cualquiera","delivery_date":"YYYY-MM-DD"}\n'
        '- {"type":"update_address","delivery_id":123,"address_raw":"calle y altura","locality":"Córdoba"}\n'
        '- {"type":"update_amount","delivery_id":123,"amount_ars":35000,"payment_status":"contra_entrega|transferencia|pagado"}\n'
        '- {"type":"add","delivery":{"delivery_date":"YYYY-MM-DD","address_raw":"","locality":"Córdoba","time_from":"","time_to":"","time_slot":"cualquiera","customer_name":"","customer_phone":"","facebook_profile":"","product_summary":"","amount_ars":0,"payment_status":"contra_entrega","notes":""}}\n'
        '- {"type":"recalculate"}\n'
        "Reglas estrictas:\n"
        "- Si el repartidor dicta o pega una dirección nueva (o un chat completo de venta) aunque no diga 'agregá', devolvé acción(es) 'add'.\n"
        "- Si pide links/enlaces de Google Maps, el mapa o rearmar el recorrido, devolvé 'recalculate'.\n"
        "- Para modificar/cancelar/entregar/reprogramar usá SIEMPRE el 'id' exacto de la lista de entregas actuales (nunca inventes IDs).\n"
        "- Si el usuario hace una pregunta (cuánto falta, cuánto cobrar, próxima parada, a qué hora salir), devolvé actions: [] y respondé con precisión en reply_note usando el resumen_actual y recorrido_actual.\n"
        "- Nunca uses emojis."
    )

    hist_block = ""
    if history:
        recent = history[-6:]
        hist_lines = [f"{'Usuario' if h.get('role') == 'user' else 'Asistente'}: {h.get('text', '')}" for h in recent if h.get("text")]
        if hist_lines:
            hist_block = "Conversación reciente:\n" + "\n".join(hist_lines) + "\n\n"

    summary_ctx = {
        "pendientes": pending_count,
        "entregadas": delivered_count,
        "canceladas": cancelled_count,
        "pendiente_cobrar_ars": to_collect,
        "recorrido_actual": route_ctx,
    }
    user_prompt = (
        f"Resumen actual:\n{json.dumps(summary_ctx, ensure_ascii=False)}\n\n"
        f"Entregas actuales:\n{json.dumps(compact, ensure_ascii=False)}\n\n"
        f"{hist_block}"
        f"Mensaje del repartidor:\n{text}"
    )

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
            acts = parsed.get("actions") if isinstance(parsed.get("actions"), list) else []
            return acts, (parsed.get("reply_note") or "").strip()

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
        acts = parsed.get("actions") if isinstance(parsed.get("actions"), list) else []
        return acts, (parsed.get("reply_note") or "").strip()
    except Exception:
        return None, ""


def execute_assistant_command(
    text: str,
    date_str: str,
    settings: dict,
    departure_time: str = "",
    origin_override: dict | None = None,
    history: list[dict] | None = None,
    mobile_maps: bool = False,
) -> dict:
    target_date = (date_str or today_cordoba()).strip()
    low_norm = _norm(text)
    deliveries = list_deliveries(target_date)
    fast_preview = build_optimized_route(
        deliveries,
        settings,
        persist_order=False,
        departure_time=departure_time,
        use_live_osrm=False,
        origin_override=origin_override,
        mobile_maps=mobile_maps,
    )

    # Usar la misma numeración que muestran los enlaces aun antes de guardar el primer recorrido.
    active = [d for d in deliveries if d["status"] in ("pendiente", "en_camino")]
    if not any(d.get("route_order") for d in active):
        finished = [d for d in deliveries if d["status"] not in ("pendiente", "en_camino")]
        deliveries = fast_preview["ordered_stops"] + fast_preview["unlocated_stops"] + finished

    # Las consultas simples no necesitan IA, tiempos de viaje en vivo ni escrituras.
    maps_request = _is_maps_request(low_norm)
    if maps_request or _is_status_request(low_norm):
        return {
            "ok": True,
            "engine": "heuristic",
            "reply": _maps_answer(fast_preview, target_date) if maps_request else _build_status_answer(
                low_norm, deliveries, fast_preview, target_date
            ),
            "actions_done": [],
            "show_route_links": maps_request and bool(active),
            "route": fast_preview,
        }

    actions, ai_note = _ai_plan(text, deliveries, target_date, settings, route_preview=fast_preview, history=history)
    engine = (settings.get("ai_provider") or "gemini").lower() if actions is not None else "heuristic"

    # Si la IA falló o devolvió vacío sin nota, respaldar con la heurística local
    if actions is None or (not actions and not ai_note):
        heuristic_actions = _heuristic_plan(text, deliveries, target_date)
        if heuristic_actions:
            actions = heuristic_actions
            engine = "heuristic"
        elif actions is None:
            actions = []

    summary_lines: list[str] = []
    actions_done: list[dict] = []
    gmaps_key = settings.get("google_maps_api_key") or ""
    mutated = False
    wants_recalc = False
    is_query = False
    delivery_ids = {d["id"] for d in deliveries}

    for act in actions:
        if not isinstance(act, dict):
            continue
        atype = (act.get("type") or "").strip().lower()
        did = _safe_int(act.get("delivery_id"), 0)
        if did and did not in delivery_ids:
            continue

        if atype == "query":
            is_query = True
            continue

        if atype == "cancel" and did:
            item = get_delivery(did)
            if item:
                update_delivery(did, {"status": "cancelado", "route_order": 0})
                label = item.get("customer_name") or item.get("address_raw")
                summary_lines.append(f"Cancelé: {label} ({item.get('address_raw')}).")
                actions_done.append({"type": "cancel", "id": did})
                mutated = True

        elif atype == "deliver" and did:
            item = get_delivery(did)
            if item:
                update_delivery(did, {"status": "entregado"})
                label = item.get("customer_name") or item.get("address_raw")
                summary_lines.append(f"Marqué como entregada: {label} ({item.get('address_raw')}).")
                actions_done.append({"type": "deliver", "id": did})
                mutated = True

        elif atype == "reopen" and did:
            item = get_delivery(did)
            if item:
                update_delivery(did, {"status": "pendiente", "route_order": 0})
                summary_lines.append(f"Volví a pendiente: {item.get('address_raw')}.")
                actions_done.append({"type": "reopen", "id": did})
                mutated = True

        elif atype == "reschedule" and did:
            item = get_delivery(did)
            if item:
                patch = {}
                if act.get("time_from"):
                    patch["time_from"] = str(act["time_from"]).strip()
                if act.get("time_to"):
                    patch["time_to"] = str(act["time_to"]).strip()
                if act.get("delivery_date"):
                    patch["delivery_date"] = str(act["delivery_date"]).strip()
                    patch["route_order"] = 0
                tf = patch.get("time_from", item.get("time_from") or "")
                tt = patch.get("time_to", item.get("time_to") or "")
                patch["time_slot"] = act.get("time_slot") or infer_time_slot(tf, tt, text)
                update_delivery(did, patch)
                where = f"fecha {patch['delivery_date']}" if "delivery_date" in patch else (f"horario {tf} a {tt}" if (tf or tt) else f"franja {patch['time_slot']}")
                summary_lines.append(f"Reprogramé {item.get('address_raw')} ({where}).")
                actions_done.append({"type": "reschedule", "id": did})
                mutated = True

        elif atype == "update_address" and did and act.get("address_raw"):
            item = get_delivery(did)
            if item:
                new_addr = str(act["address_raw"]).strip()
                new_loc = str(act.get("locality") or item.get("locality") or "Córdoba").strip()
                geo = geocode_address(new_addr, new_loc, google_api_key=gmaps_key)
                update_delivery(
                    did,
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
                actions_done.append({"type": "update_address", "id": did})
                mutated = True

        elif atype == "update_amount" and did:
            item = get_delivery(did)
            if item:
                patch = {}
                if act.get("amount_ars") is not None:
                    patch["amount_ars"] = _safe_int(act.get("amount_ars"), 0)
                if act.get("payment_status"):
                    patch["payment_status"] = str(act["payment_status"]).strip()
                if patch:
                    update_delivery(did, patch)
                    detail = "Pagado" if patch.get("payment_status") == "pagado" else f"${patch.get('amount_ars', item.get('amount_ars', 0)):,}".replace(",", ".")
                    summary_lines.append(f"Actualicé cobro de {item.get('address_raw')} ({detail}).")
                    actions_done.append({"type": "update_amount", "id": did})
                    mutated = True

        elif atype == "add" and isinstance(act.get("delivery"), dict):
            d_in = dict(act["delivery"])
            addr = str(d_in.get("address_raw") or "").strip()
            if addr:
                loc = str(d_in.get("locality") or "Córdoba").strip()
                geo = geocode_address(addr, loc, google_api_key=gmaps_key)
                tf = str(d_in.get("time_from") or "").strip()
                tt = str(d_in.get("time_to") or "").strip()
                d_in["delivery_date"] = str(d_in.get("delivery_date") or target_date).strip()
                d_in["locality"] = geo["locality"] if geo["status"] in ("ok", "approx") else loc
                d_in["address_normalized"] = geo["formatted_address"]
                d_in["lat"] = geo["lat"]
                d_in["lng"] = geo["lng"]
                d_in["geocode_status"] = geo["status"]
                d_in["time_from"] = tf
                d_in["time_to"] = tt
                d_in["time_slot"] = str(d_in.get("time_slot") or "").strip() or infer_time_slot(tf, tt, text)
                d_in["amount_ars"] = _safe_int(d_in.get("amount_ars"), 0)
                d_in["source"] = "chat_operativo"
                created = create_delivery(d_in)
                extras = []
                if created.get("customer_name"):
                    extras.append(created["customer_name"])
                if tf or tt:
                    extras.append(f"{tf or '...'} a {tt or '...'}")
                if created.get("amount_ars"):
                    extras.append(f"${created['amount_ars']:,}".replace(",", "."))
                if geo["status"] == "approx":
                    extras.append("dirección aproximada")
                elif geo["status"] != "ok":
                    extras.append("sin ubicar en mapa")
                extra_txt = f" ({' · '.join(extras)})" if extras else ""
                summary_lines.append(f"Agregué nueva parada: {created['address_raw']}{extra_txt}.")
                actions_done.append({"type": "add", "id": created["id"]})
                mutated = True

        elif atype == "recalculate":
            wants_recalc = True
            actions_done.append({"type": "recalculate"})

    explicit_links = any(w in low_norm for w in ("map", "link", "enlace", "ruta", "recorrido", "salida"))

    if mutated or wants_recalc or explicit_links:
        refreshed = list_deliveries(target_date)
        route = build_optimized_route(
            refreshed,
            settings,
            persist_order=True,
            departure_time=departure_time,
            use_live_osrm=True,
            origin_override=origin_override,
            mobile_maps=mobile_maps,
        )
    else:
        refreshed = deliveries
        route = fast_preview

    if actions_done:
        if wants_recalc and not summary_lines and route.get("legs"):
            summary_lines.append("Recorrido listo con tus enlaces de Google Maps.")
        if route.get("total_stops", 0) > 0:
            summary_lines.append(
                f"Recorrido actualizado: {route['total_stops']} parada(s) pendiente(s) en {route.get('shift_count', 1)} salida(s) · "
                f"Duración estimada de {route.get('estimated_duration_label', '')} · ~{route['total_km']} km."
            )
        if route["unlocated_count"]:
            summary_lines.append("Hay direcciones sin ubicar. Revisalas antes de sumarlas al recorrido.")
        elif not route["total_stops"]:
            summary_lines.append("No quedan entregas pendientes para la fecha seleccionada.")
        reply = "\n".join(summary_lines)
    elif is_query:
        reply = _build_status_answer(low_norm, refreshed, route, target_date)
    elif ai_note:
        reply = ai_note
    else:
        reply = (
            "No pude identificar qué entrega querías modificar. Probá decirme el nombre, la calle o el número de parada.\n"
            "Ejemplos:\n"
            "- Agregar: 'Av. Colón 2450 de 14 a 16, cliente Juan, cobra 35 mil'\n"
            "- Cancelar: 'Canceló Juan Pérez' o 'Cancelá parada 2'\n"
            "- Entregar: 'Entregué la parada 1'\n"
            "- Reprogramar: 'Cambiá Bedoya 650 de 16 a 18'\n"
            "- Mapa: 'Dame los links de Google Maps'"
        )

    wants_links = (mutated or wants_recalc or explicit_links) and bool(route["legs"] or route["unlocated_stops"])

    return {
        "ok": True,
        "engine": engine,
        "reply": reply,
        "actions_done": actions_done,
        "show_route_links": wants_links,
        "route": route,
    }


def looks_like_route_command(text: str) -> bool:
    low = _norm(text)
    return _is_maps_request(low) or _is_status_request(low) or any(
        k in low
        for k in (
            "cancel",
            "anul",
            "entregad",
            "entregue",
            "ya entreg",
            "reprogram",
            "cambia el horario",
            "cambia la direccion",
            "rearm",
            "recalcul",
            "parada ",
            "links de maps",
            "google maps",
        )
    )
