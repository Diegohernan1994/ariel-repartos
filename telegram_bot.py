import json
import os
import threading
import time
import urllib.parse
import urllib.request

from assistant_service import execute_assistant_command, looks_like_route_command
from db import create_delivery, get_settings, list_deliveries, today_cordoba
from routing_service import build_optimized_route, geocode_address
from voice_parser import parse_deliveries_from_text, transcribe_audio_bytes

BOT_STATUS = {
    "running": False,
    "username": "",
    "last_error": "",
    "last_poll_at": "",
}


def _tg_call(token: str, method: str, payload: dict | None = None, timeout: int = 25) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload or {}).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="POST" if data else "GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _tg_send(token: str, chat_id: int | str, text: str) -> None:
    try:
        _tg_call(token, "sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}, timeout=12)
    except Exception:
        pass


def _tg_download_file(token: str, file_id: str) -> bytes:
    info = _tg_call(token, "getFile", {"file_id": file_id}, timeout=15)
    file_path = info.get("result", {}).get("file_path")
    if not file_path:
        raise RuntimeError("No se pudo obtener el archivo de audio desde Telegram.")
    url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    with urllib.request.urlopen(url, timeout=25) as resp:
        return resp.read()


def _is_chat_allowed(chat_id: int | str, allowed_raw: str) -> bool:
    clean = (allowed_raw or "").strip()
    if not clean:
        return True
    allowed = {x.strip() for x in clean.split(",") if x.strip()}
    return str(chat_id) in allowed


def _format_today_list(date_str: str) -> str:
    items = list_deliveries(date_str)
    if not items:
        return f"No hay entregas cargadas para {date_str}."
    lines = [f"Entregas para {date_str} ({len(items)}):"]
    for idx, d in enumerate(items, start=1):
        horario = ""
        if d.get("time_from") and d.get("time_to"):
            horario = f" [{d['time_from']}-{d['time_to']}]"
        elif d.get("time_from"):
            horario = f" [desde {d['time_from']}]"
        elif d.get("time_to"):
            horario = f" [hasta {d['time_to']}]"
        elif d.get("time_slot") and d["time_slot"] != "cualquiera":
            horario = f" [{d['time_slot']}]"
        monto = f" | Cobrar ${d['amount_ars']:,}".replace(",", ".") if d.get("amount_ars") else ""
        perfil = f" | FB: {d['facebook_profile']}" if d.get("facebook_profile") else ""
        lines.append(f"{idx}. {d['address_raw']} ({d.get('locality') or 'Córdoba'}){horario}{monto}{perfil} - {d['status']}")
    return "\n".join(lines)


def _handle_message(token: str, msg: dict) -> None:
    chat_id = msg.get("chat", {}).get("id")
    if not chat_id:
        return
    settings = get_settings()
    if not _is_chat_allowed(chat_id, settings.get("telegram_allowed_chat_ids", "")):
        _tg_send(token, chat_id, f"Chat ID {chat_id} no autorizado. Agregalo en Configuración de Ariel Repartos.")
        return

    text = (msg.get("text") or "").strip()
    voice = msg.get("voice") or msg.get("audio")

    if text.startswith("/start") or text.startswith("/ayuda"):
        _tg_send(
            token,
            chat_id,
            "Ariel Repartos listo.\n\n"
            "- Mandame una nota de voz o un mensaje con una o varias direcciones y horarios de entrega.\n"
            "- Ejemplo: 'Av. Colón 2450 de 14 a 16, cliente Juan, cobra 35 mil, perfil Córdoba Hogar'.\n"
            "- Comandos:\n"
            "  /hoy - Ver entregas de hoy\n"
            "  /ruta - Armar recorrido optimizado en Google Maps\n"
            f"- Tu Chat ID: {chat_id}",
        )
        return

    if text.startswith("/hoy"):
        _tg_send(token, chat_id, _format_today_list(today_cordoba()))
        return

    if text.startswith("/ruta"):
        date_str = today_cordoba()
        deliveries = list_deliveries(date_str)
        route = build_optimized_route(deliveries, settings, persist_order=True)
        if not route["ordered_stops"]:
            _tg_send(token, chat_id, "No hay entregas pendientes con ubicación confirmada para armar la ruta de hoy.")
            return
        lines = [
            f"Recorrido optimizado ({date_str}): {route['total_stops']} paradas | ~{route['total_km']} km | ~{route['estimated_minutes']} min",
            "",
        ]
        for s in route["ordered_stops"]:
            win = f"{s['time_from']}-{s['time_to']}" if s.get("time_from") or s.get("time_to") else s["slot_label"]
            lines.append(f"{s['route_order']}. {s['address_raw']} ({win})")
        lines.append("")
        for leg in route["legs"]:
            lines.append(f"{leg['label']}:\n{leg['google_maps_url']}")
        if route["unlocated_count"] > 0:
            lines.append(f"\nAtención: {route['unlocated_count']} parada(s) no se pudieron ubicar en el mapa. Revisalas en el panel.")
        _tg_send(token, chat_id, "\n".join(lines))
        return

    source = "telegram_texto"
    if voice:
        source = "telegram_voz"
        _tg_send(token, chat_id, "Escuchando audio y cargando paradas...")
        try:
            audio_bytes = _tg_download_file(token, voice["file_id"])
            mime = voice.get("mime_type") or "audio/ogg"
            text, _ = transcribe_audio_bytes(audio_bytes, mime, settings)
        except Exception as exc:
            _tg_send(token, chat_id, f"No pude transcribir el audio: {exc}")
            return

    if not text:
        return

    if looks_like_route_command(text):
        res = execute_assistant_command(text, date_str=today_cordoba(), settings=settings)
        route = res["route"]
        lines = []
        if source == "telegram_voz":
            lines.append(f'Transcripto: "{text}"\n')
        lines.append(res["reply"])
        if res.get("show_route_links"):
            lines.append("")
            for leg in route["legs"]:
                lines.append(f"{leg['label']}:\n{leg['google_maps_url']}")
            for stop in route["unlocated_stops"]:
                lines.append(f"Buscar {stop['address_raw']} en Maps:\n{stop['maps_search_url']}")
        _tg_send(token, chat_id, "\n".join(lines))
        return

    parsed, engine = parse_deliveries_from_text(text, settings, default_date=today_cordoba())
    if not parsed:
        _tg_send(token, chat_id, f"Recibí: '{text}', pero no pude identificar una dirección clara. Probá indicar calle y altura.")
        return

    created = []
    for item in parsed:
        geo = geocode_address(
            item["address_raw"],
            item.get("locality") or "Córdoba",
            google_api_key=settings.get("google_maps_api_key") or "",
        )
        item["address_normalized"] = geo["formatted_address"]
        item["locality"] = geo["locality"]
        item["lat"] = geo["lat"]
        item["lng"] = geo["lng"]
        item["geocode_status"] = geo["status"]
        item["source"] = source
        created.append(create_delivery(item))

    lines = [f"Cargué {len(created)} entrega(s) ({engine}):"]
    if source == "telegram_voz":
        lines.insert(0, f"Transcripto: \"{text}\"\n")
    for d in created:
        geo_tag = "Ubicado" if d["geocode_status"] == "ok" else "Revisar dirección"
        win = f"{d['time_from']}-{d['time_to']}" if d.get("time_from") or d.get("time_to") else d.get("time_slot")
        lines.append(f"- {d['address_raw']} ({d['locality']}) | Horario: {win} | Mapa: {geo_tag}")
    lines.append("\nEnviá /ruta cuando quieras armar el recorrido en Google Maps.")
    _tg_send(token, chat_id, "\n".join(lines))


def _poll_loop() -> None:
    offset = 0
    while True:
        try:
            settings = get_settings()
            token = (settings.get("telegram_bot_token") or "").strip()
            if not token:
                BOT_STATUS["running"] = False
                BOT_STATUS["username"] = ""
                time.sleep(6)
                continue

            if not BOT_STATUS["running"] or not BOT_STATUS["username"]:
                me = _tg_call(token, "getMe", timeout=10)
                if me.get("ok"):
                    BOT_STATUS["username"] = me["result"].get("username", "")
                    BOT_STATUS["running"] = True
                    BOT_STATUS["last_error"] = ""

            resp = _tg_call(
                token,
                "getUpdates",
                {"offset": offset, "timeout": 20, "allowed_updates": ["message"]},
                timeout=30,
            )
            BOT_STATUS["last_poll_at"] = time.strftime("%H:%M:%S")
            for upd in resp.get("result", []):
                offset = max(offset, int(upd["update_id"]) + 1)
                if "message" in upd:
                    _handle_message(token, upd["message"])
        except Exception as exc:
            BOT_STATUS["last_error"] = str(exc)[:180]
            time.sleep(5)


def start_telegram_bot_if_enabled() -> None:
    if os.environ.get("ENABLE_TELEGRAM", "1") != "1":
        return
    t = threading.Thread(target=_poll_loop, name="repartos-telegram-bot", daemon=True)
    t.start()
