import base64
import json
import mimetypes
import os
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from assistant_service import execute_assistant_command
from db import (
    archive_deliveries_for_date,
    clear_route_order,
    create_delivery,
    delete_deliveries_for_date,
    delete_delivery,
    get_delivery,
    get_settings,
    init_db,
    list_deliveries,
    list_deliveries_history,
    now_cordoba,
    today_cordoba,
    update_delivery,
    update_settings,
)
from routing_service import build_optimized_route, geocode_address
from support_service import submit_support_report
from telegram_bot import BOT_STATUS, start_telegram_bot_if_enabled
from voice_parser import infer_time_slot, parse_deliveries_from_text, transcribe_audio_bytes

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("application/vnd.android.package-archive", ".apk")


def _mask_secret(value: str) -> str:
    v = (value or "").strip()
    if len(v) <= 8:
        return "********" if v else ""
    return v[:4] + "..." + v[-4:]


class RepartosHandler(BaseHTTPRequestHandler):
    server_version = "ArielRepartos/1.0"

    def log_message(self, format, *args):
        print(f"[{self.log_date_time_string()}] {self.address_string()} {format % args}")

    def _send_json(self, payload: dict, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 15 * 1024 * 1024:
            raise ValueError("Payload demasiado grande.")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        full_path = os.path.abspath(os.path.join(PUBLIC_DIR, clean))
        if not full_path.startswith(os.path.abspath(PUBLIC_DIR)) or not os.path.isfile(full_path):
            self._send_json({"error": "Recurso no encontrado"}, 404)
            return
        mime, _ = mimetypes.guess_type(full_path)
        with open(full_path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", (mime or "application/octet-stream") + ("; charset=utf-8" if (mime or "").startswith("text/") or (mime or "").endswith("+json") or mime == "application/json" else ""))
        self.send_header("Content-Length", str(len(data)))
        if clean.endswith(".apk"):
            self.send_header("Content-Disposition", 'attachment; filename="Ariel-Repartos.apk"')
            self.send_header("Cache-Control", "no-store")
        if clean in ("sw.js", "index.html", "manifest.webmanifest"):
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/health/ready":
            now = now_cordoba()
            self._send_json({
                "ok": True, "service": "ariel-repartos", "today": now.date().isoformat(),
                "server_now": now.isoformat(timespec="milliseconds"),
            })
            return

        if path == "/api/deliveries":
            now = now_cordoba()
            date_str = (qs.get("date") or [now.date().isoformat()])[0]
            departure_time = (qs.get("departure_time") or [""])[0]
            items = list_deliveries(date_str)
            pending_count = sum(1 for d in items if d["status"] in ("pendiente", "en_camino"))
            delivered_count = sum(1 for d in items if d["status"] == "entregado")
            cancelled_count = sum(1 for d in items if d["status"] == "cancelado")
            to_collect = sum(
                int(d.get("amount_ars") or 0)
                for d in items
                if d["status"] in ("pendiente", "en_camino") and d.get("payment_status") != "pagado"
            )
            settings = get_settings()
            preview = build_optimized_route(
                items, settings, persist_order=False, use_live_osrm=False,
                now=now, departure_time=departure_time,
            )
            route_summary = {
                "has_route": preview["total_stops"] > 0,
                "late_count": preview["late_count"],
                "origin_address": preview["origin"]["address"],
                "shift_count": preview["shift_count"],
                "suggested_departure": preview["suggested_departure"],
                "estimated_end_time": preview["estimated_end_time"],
                "estimated_return_time": preview["estimated_return_time"],
                "estimated_duration_label": preview["estimated_duration_label"],
                "return_km": preview["return_km"],
                "return_drive_minutes": preview["return_drive_minutes"],
                "total_km": preview["total_km"],
                "shifts": [
                    {
                        "label": leg["label"],
                        "departure_time": leg["departure_time"],
                        "departure_window_label": leg["departure_window_label"],
                        "departure_window_from": leg.get("departure_window_from", leg["departure_time"]),
                        "departure_window_to": leg.get("departure_window_to", leg["departure_time"]),
                        "return_time": leg["return_time"],
                        "return_day_offset": leg["return_day_offset"],
                        "duration_label": leg["duration_label"],
                    }
                    for i, leg in enumerate(preview["legs"])
                    if i == 0 or leg["shift_number"] != preview["legs"][i - 1]["shift_number"]
                ],
            }
            self._send_json(
                {
                    "date": date_str,
                    "server_now": now.isoformat(timespec="milliseconds"),
                    "deliveries": items,
                    "summary": {
                        "total": len(items),
                        "pending": pending_count,
                        "delivered": delivered_count,
                        "cancelled": cancelled_count,
                        "to_collect_ars": to_collect,
                    },
                    "route_summary": route_summary,
                }
            )
            return

        if path == "/api/history":
            date_from = (qs.get("from") or [""])[0]
            date_to = (qs.get("to") or [""])[0]
            status = (qs.get("status") or ["all"])[0]
            profile = (qs.get("profile") or ["all"])[0]
            q = (qs.get("q") or [""])[0]
            result = list_deliveries_history(
                date_from=date_from,
                date_to=date_to,
                status=status,
                facebook_profile=profile,
                query=q,
            )
            self._send_json(result)
            return

        if path == "/api/settings":
            s = get_settings()
            safe = dict(s)
            safe["google_maps_api_key_set"] = bool(s.get("google_maps_api_key"))
            safe["google_maps_api_key"] = _mask_secret(s.get("google_maps_api_key", ""))
            safe["ai_api_key_set"] = bool(s.get("ai_api_key"))
            safe["ai_api_key"] = "********" if safe["ai_api_key_set"] else ""
            safe["telegram_bot_token_set"] = bool(s.get("telegram_bot_token"))
            safe["telegram_bot_token"] = _mask_secret(s.get("telegram_bot_token", ""))
            safe["smtp_pass_set"] = bool(s.get("smtp_pass"))
            safe["smtp_pass"] = "********" if safe["smtp_pass_set"] else ""
            safe["telegram_status"] = BOT_STATUS
            self._send_json({"settings": safe})
            return

        if path == "/" or not path.startswith("/api/"):
            self._serve_static("index.html" if path == "/" else path)
            return

        self._send_json({"error": "Endpoint no encontrado"}, 404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json()
        except Exception as exc:
            self._send_json({"error": f"JSON inválido: {exc}"}, 400)
            return

        if path == "/api/deliveries":
            try:
                settings = get_settings()
                address_raw = (body.get("address_raw") or "").strip()
                locality = (body.get("locality") or "Córdoba").strip()
                geo = geocode_address(address_raw, locality, settings.get("google_maps_api_key") or "")
                tf = (body.get("time_from") or "").strip()
                tt = (body.get("time_to") or "").strip()
                slot = (body.get("time_slot") or "").strip() or infer_time_slot(tf, tt, body.get("notes", ""))
                item = create_delivery(
                    {
                        **body,
                        "locality": geo["locality"] if geo["status"] == "ok" else locality,
                        "address_normalized": geo["formatted_address"],
                        "lat": geo["lat"],
                        "lng": geo["lng"],
                        "geocode_status": geo["status"],
                        "time_slot": slot,
                    }
                )
                self._send_json({"delivery": item}, 201)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)
            return

        if path == "/api/deliveries/parse-voice":
            settings = get_settings()
            date_str = (body.get("delivery_date") or today_cordoba()).strip()
            text = (body.get("text") or "").strip()
            audio_b64 = (body.get("audio_base64") or "").strip()
            audio_mime = (body.get("audio_mime") or "audio/webm").strip()
            save_directly = bool(body.get("save", True))
            is_chat = bool(body.get("is_chat", False))
            source = (body.get("source") or "voz_web").strip()
            transcript_engine = ""

            if audio_b64 and not text:
                try:
                    raw_audio = base64.b64decode(audio_b64)
                    text, transcript_engine = transcribe_audio_bytes(raw_audio, audio_mime, settings)
                except Exception as exc:
                    self._send_json({"error": f"No pude transcribir el audio: {exc}"}, 400)
                    return

            if not text:
                self._send_json({"error": "No recibí texto ni audio para procesar."}, 400)
                return

            parsed_items, parse_engine = parse_deliveries_from_text(
                text,
                settings,
                default_date=date_str,
                is_chat=is_chat,
            )
            if not parsed_items:
                self._send_json(
                    {
                        "error": "No pude identificar direcciones en el dictado. Probá decir calle y altura.",
                        "transcript": text,
                    },
                    422,
                )
                return

            saved = []
            for item in parsed_items:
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
                if save_directly:
                    saved.append(create_delivery(item))
                else:
                    saved.append(item)

            self._send_json(
                {
                    "transcript": text,
                    "transcript_engine": transcript_engine,
                    "parse_engine": parse_engine,
                    "created_count": len(saved),
                    "deliveries": saved,
                },
                201 if save_directly else 200,
            )
            return

        if path == "/api/route/optimize":
            settings = get_settings()
            date_str = (body.get("date") or today_cordoba()).strip()
            departure_time = (body.get("departure_time") or "").strip()
            origin_override = None
            if body.get("origin_lat") is not None and body.get("origin_lng") is not None:
                try:
                    origin_override = {
                        "lat": float(body["origin_lat"]),
                        "lng": float(body["origin_lng"]),
                        "address": (body.get("origin_label") or "Mi ubicación actual (GPS)").strip(),
                    }
                except Exception:
                    origin_override = None
            deliveries = list_deliveries(date_str)
            # Attempt geocoding for any pending unlocated stop first
            for d in deliveries:
                if d["status"] in ("pendiente", "en_camino") and (d.get("lat") is None or d.get("lng") is None):
                    geo = geocode_address(
                        d["address_raw"],
                        d.get("locality") or "Córdoba",
                        google_api_key=settings.get("google_maps_api_key") or "",
                    )
                    if geo["status"] in ("ok", "approx") and geo["lat"] is not None:
                        update_delivery(
                            d["id"],
                            {
                                "address_normalized": geo["formatted_address"],
                                "locality": geo["locality"],
                                "lat": geo["lat"],
                                "lng": geo["lng"],
                                "geocode_status": geo["status"],
                            },
                        )
            deliveries = list_deliveries(date_str)
            route = build_optimized_route(
                deliveries,
                settings,
                persist_order=True,
                departure_time=departure_time,
                origin_override=origin_override,
                mobile_maps=body.get("mobile_maps") is True,
            )
            self._send_json({"date": date_str, "route": route})
            return

        if path == "/api/assistant/command":
            settings = get_settings()
            date_str = (body.get("date") or today_cordoba()).strip()
            departure_time = (body.get("departure_time") or "").strip()
            origin_override = None
            if body.get("origin_lat") is not None and body.get("origin_lng") is not None:
                try:
                    origin_override = {
                        "lat": float(body["origin_lat"]),
                        "lng": float(body["origin_lng"]),
                        "address": (body.get("origin_label") or "Mi ubicación actual (GPS)").strip(),
                    }
                except Exception:
                    origin_override = None
            text = (body.get("text") or "").strip()
            audio_b64 = (body.get("audio_base64") or "").strip()
            audio_mime = (body.get("audio_mime") or "audio/webm").strip()
            transcript = text

            if audio_b64 and not text:
                try:
                    raw_audio = base64.b64decode(audio_b64)
                    transcript, _ = transcribe_audio_bytes(raw_audio, audio_mime, settings)
                except Exception as exc:
                    self._send_json({"error": f"No pude transcribir el audio: {exc}"}, 400)
                    return

            if not transcript:
                self._send_json({"error": "Escribí o dictá una instrucción para el recorrido."}, 400)
                return

            history = body.get("history") if isinstance(body.get("history"), list) else None
            try:
                result = execute_assistant_command(
                    transcript,
                    date_str=date_str,
                    settings=settings,
                    departure_time=departure_time,
                    origin_override=origin_override,
                    history=history,
                    mobile_maps=body.get("mobile_maps") is True,
                )
                result["transcript"] = transcript
                self._send_json(result)
            except Exception as exc:
                self._send_json({"error": f"No pude procesar la instrucción: {exc}"}, 500)
            return

        if path == "/api/support/report":
            settings = get_settings()
            try:
                result = submit_support_report(body, settings)
                self._send_json(result, 201)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:
                self._send_json({"error": f"No pude registrar el reporte: {exc}"}, 500)
            return

        if path == "/api/route/clear":
            date_str = (body.get("date") or today_cordoba()).strip()
            count = clear_route_order(date_str)
            self._send_json({"ok": True, "date": date_str, "updated_count": count})
            return

        if path == "/api/deliveries/archive":
            date_str = (body.get("date") or today_cordoba()).strip()
            scope = (body.get("scope") or "all").strip()
            count = archive_deliveries_for_date(date_str, scope=scope)
            self._send_json({"ok": True, "date": date_str, "scope": scope, "archived_count": count})
            return

        if path == "/api/deliveries/clear":
            date_str = (body.get("date") or today_cordoba()).strip()
            scope = (body.get("scope") or "all").strip()
            count = delete_deliveries_for_date(date_str, scope=scope)
            self._send_json({"ok": True, "date": date_str, "scope": scope, "deleted_count": count})
            return

        m_geo = re.match(r"^/api/deliveries/(\d+)/geocode$", path)
        if m_geo:
            did = int(m_geo.group(1))
            existing = get_delivery(did)
            if not existing:
                self._send_json({"error": "Entrega no encontrada"}, 404)
                return
            settings = get_settings()
            addr = (body.get("address_raw") or existing["address_raw"]).strip()
            loc = (body.get("locality") or existing["locality"] or "Córdoba").strip()
            geo = geocode_address(addr, loc, google_api_key=settings.get("google_maps_api_key") or "")
            updated = update_delivery(
                did,
                {
                    "address_raw": addr,
                    "locality": geo["locality"] if geo["status"] == "ok" else loc,
                    "address_normalized": geo["formatted_address"],
                    "lat": geo["lat"],
                    "lng": geo["lng"],
                    "geocode_status": geo["status"],
                },
            )
            self._send_json({"delivery": updated, "geocode": geo})
            return

        if path == "/api/settings":
            patch = dict(body)
            # Don't overwrite secrets with masked placeholders
            for secret_key in ("google_maps_api_key", "ai_api_key", "telegram_bot_token", "smtp_pass"):
                if secret_key in patch:
                    val = str(patch[secret_key] or "").strip()
                    if "..." in val or val == "********":
                        patch.pop(secret_key, None)
            # Re-geocode origin if origin_address changed
            current = get_settings()
            if (current.get("ai_api_key") and patch.get("ai_provider", current["ai_provider"]) != current["ai_provider"]
                    and "ai_api_key" not in patch):
                self._send_json({"error": "Ingresá una clave del nuevo motor para cambiar de proveedor."}, 400)
                return
            new_origin = (patch.get("origin_address") or "").strip()
            if new_origin and new_origin != current.get("origin_address"):
                api_key = patch.get("google_maps_api_key") or current.get("google_maps_api_key") or ""
                geo = geocode_address(new_origin, "Córdoba", google_api_key=api_key)
                if geo["status"] == "ok":
                    patch["origin_lat"] = geo["lat"]
                    patch["origin_lng"] = geo["lng"]
            updated = update_settings(patch)
            self._send_json({"ok": True, "origin_lat": updated.get("origin_lat"), "origin_lng": updated.get("origin_lng")})
            return

        self._send_json({"error": "Endpoint no encontrado"}, 404)

    def do_PATCH(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        m = re.match(r"^/api/deliveries/(\d+)$", parsed.path)
        if not m:
            self._send_json({"error": "Endpoint no encontrado"}, 404)
            return
        did = int(m.group(1))
        existing = get_delivery(did)
        if not existing:
            self._send_json({"error": "Entrega no encontrada"}, 404)
            return
        try:
            body = self._read_json()
        except Exception as exc:
            self._send_json({"error": f"JSON inválido: {exc}"}, 400)
            return

        # Re-geocode if address or locality changed
        if ("address_raw" in body and body["address_raw"].strip() != existing["address_raw"]) or (
            "locality" in body and body["locality"].strip() != existing["locality"]
        ):
            settings = get_settings()
            addr = (body.get("address_raw") or existing["address_raw"]).strip()
            loc = (body.get("locality") or existing["locality"] or "Córdoba").strip()
            geo = geocode_address(addr, loc, google_api_key=settings.get("google_maps_api_key") or "")
            body["address_normalized"] = geo["formatted_address"]
            body["lat"] = geo["lat"]
            body["lng"] = geo["lng"]
            body["geocode_status"] = geo["status"]

        if ("time_from" in body or "time_to" in body) and "time_slot" not in body:
            tf = body.get("time_from", existing["time_from"])
            tt = body.get("time_to", existing["time_to"])
            body["time_slot"] = infer_time_slot(tf, tt, body.get("notes", existing["notes"]))

        updated = update_delivery(did, body)
        self._send_json({"delivery": updated})

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        m = re.match(r"^/api/deliveries/(\d+)$", parsed.path)
        if not m:
            self._send_json({"error": "Endpoint no encontrado"}, 404)
            return
        did = int(m.group(1))
        ok = delete_delivery(did)
        if not ok:
            self._send_json({"error": "Entrega no encontrada"}, 404)
            return
        self._send_json({"ok": True, "deleted_id": did})


def run_server() -> None:
    init_db()
    start_telegram_bot_if_enabled()
    port = int(os.environ.get("PORT") or 4568)
    host = os.environ.get("HOST") or "0.0.0.0"
    httpd = ThreadingHTTPServer((host, port), RepartosHandler)
    print(f"Ariel Repartos escuchando en http://{host}:{port}")
    httpd.serve_forever()


if __name__ == "__main__":
    run_server()
