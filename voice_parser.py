import base64
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request

from db import today_cordoba

GRAN_CORDOBA_LOCALITIES = [
    "Villa Allende",
    "Villa Carlos Paz",
    "Carlos Paz",
    "La Calera",
    "Alta Gracia",
    "Río Ceballos",
    "Rio Ceballos",
    "Mendiolaza",
    "Unquillo",
    "Malagueño",
    "Malagueno",
    "Saldán",
    "Saldan",
    "Salsipuedes",
    "Juárez Celman",
    "Juarez Celman",
    "Estación Juárez Celman",
    "Colonia Tirolesa",
    "Malvinas Argentinas",
    "Montecristo",
    "Monte Cristo",
    "Villa Parque Santa Ana",
    "Toledo",
    "Bialet Massé",
    "Cosquín",
    "Jesús María",
    "Córdoba",
]


def infer_time_slot(time_from: str, time_to: str, raw_text: str = "") -> str:
    low = (raw_text or "").lower()
    if time_from:
        try:
            hour = int(time_from.split(":")[0])
            if hour < 13:
                return "manana"
            if hour < 16:
                return "siesta"
            if hour < 20:
                return "tarde"
            return "noche"
        except Exception:
            pass
    if any(w in low for w in ("mañana", "manana", "temprano", "mediodia", "mediodía")):
        return "manana"
    if "siesta" in low:
        return "siesta"
    if "tarde" in low:
        return "tarde"
    if "noche" in low:
        return "noche"
    return "cualquiera"


def _fmt_hhmm(h_str: str, m_str: str | None = None) -> str:
    h = int(h_str)
    m = int(m_str) if m_str else 0
    if h < 0 or h > 23 or m < 0 or m > 59:
        return ""
    return f"{h:02d}:{m:02d}"


def _extract_time_window(text: str) -> tuple[str, str, str]:
    low = text.lower()
    # "de 14 a 16", "entre las 10:30 y las 12", "14 a 16 hs", "14-16hs"
    m = re.search(
        r"(?:de|entre(?:\s+las)?)\s*(\d{1,2})(?::(\d{2}))?\s*(?:hs?|horas?)?\s*(?:a|y(?:\s+las)?|-|hasta(?:\s+las)?)\s*(\d{1,2})(?::(\d{2}))?\s*(?:hs?|horas?)?",
        low,
    )
    if not m:
        m = re.search(
            r"\b(\d{1,2})(?::(\d{2}))?\s*(?:a|-)\s*(\d{1,2})(?::(\d{2}))?\s*(?:hs|horas?)\b",
            low,
        )
    if m:
        tf = _fmt_hhmm(m.group(1), m.group(2))
        tt = _fmt_hhmm(m.group(3), m.group(4))
        return tf, tt, infer_time_slot(tf, tt, low)

    # "antes de las 17" / "hasta las 18:30"
    m_before = re.search(r"(?:antes\s+de\s+las|hasta\s+las)\s*(\d{1,2})(?::(\d{2}))?", low)
    if m_before:
        tt = _fmt_hhmm(m_before.group(1), m_before.group(2))
        return "", tt, infer_time_slot(tt, tt, low)

    # "después de las 15" / "a partir de las 14" / "a las 16"
    m_single = re.search(
        r"(?:despu[eé]s\s+de\s+las|a\s+partir\s+de\s+las|a\s+las)\s*(\d{1,2})(?::(\d{2}))?",
        low,
    )
    if m_single:
        tf = _fmt_hhmm(m_single.group(1), m_single.group(2))
        return tf, "", infer_time_slot(tf, "", low)

    return "", "", infer_time_slot("", "", low)


def _extract_amount(text: str) -> tuple[int, str]:
    low = text.lower()
    payment_status = "contra_entrega"
    if any(w in low for w in ("ya pagó", "ya pago", "pagado", "abono", "abonó", "pago hecho", "transferido")):
        payment_status = "pagado"
    elif "transferencia" in low or "transf" in low:
        payment_status = "transferencia"

    # "$35.000", "35 mil", "35500 pesos", "cobra 42.500"
    m_mil = re.search(r"\b(\d{1,3}(?:[.,]\d{1,2})?)\s*mil\b", low)
    if m_mil:
        val = float(m_mil.group(1).replace(",", "."))
        return int(round(val * 1000)), payment_status

    m_cur = re.search(
        r"(?:\$|pesos|cobra(?:r)?|efectivo|monto|sale|total)\s*[:\-]?\s*\$?\s*(\d{1,3}(?:[.,]\d{3})+|\d{4,7})",
        low,
    )
    if m_cur:
        digits = re.sub(r"[^\d]", "", m_cur.group(1))
        if digits:
            return int(digits), payment_status

    return 0, payment_status


def _extract_phone(text: str) -> str:
    m = re.search(r"(?:\+?54\s*9?\s*)?(?:0?351|0?354\d|0?11)\s*[\d\-\s]{6,10}", text)
    if not m:
        m = re.search(r"\b(?:tel(?:[eé]fono)?|cel(?:ular)?|wsp|whatsapp)\s*[:\-]?\s*([\d\s\-\+]{7,16})", text, re.I)
        if m:
            return re.sub(r"[^\d+]", "", m.group(1))
        return ""
    return re.sub(r"[^\d+]", "", m.group(0))


def _extract_locality(text: str) -> str:
    low = text.lower()
    for loc in GRAN_CORDOBA_LOCALITIES:
        if loc.lower() in low:
            if loc.lower() == "carlos paz":
                return "Villa Carlos Paz"
            if loc.lower() == "rio ceballos":
                return "Río Ceballos"
            if loc.lower() == "malagueno":
                return "Malagueño"
            if loc.lower() == "saldan":
                return "Saldán"
            if loc.lower() == "juarez celman":
                return "Juárez Celman"
            if loc.lower() == "montecristo":
                return "Monte Cristo"
            return loc
    return "Córdoba"


def _extract_facebook_profile(text: str, known_profiles: list[str] | None = None) -> str:
    low = text.lower()
    for p in known_profiles or []:
        if p and p.lower() in low:
            return p
    m = re.search(
        r"(?:desde\s+(?:el\s+)?|por\s+(?:el\s+)?)?(?:perfil(?:\s+de\s+face(?:book)?)?|face(?:book)?|cuenta(?:\s+de\s+face)?)\s+(?:de\s+)?([a-záéíóúñ0-9\s]{2,32}?)(?=[.,;\n]|$|\s+(?:cobra|paga|de\s+\d|entre|hasta|antes|despu[eé]s|cliente|para|tel|cel|wsp|whatsapp))",
        text,
        re.I,
    )
    if m:
        return m.group(1).strip(" .,-").title()
    return ""


def _extract_customer_name(text: str) -> str:
    m = re.search(
        r"(?:cliente|para|recibe|nombre|señora|señor|sr\.?|sra\.?)\s+([A-ZÁÉÍÓÚÑa-záéíóúñ]+(?:\s+[A-ZÁÉÍÓÚÑa-záéíóúñ]+)?)",
        text,
        re.I,
    )
    if m:
        candidate = m.group(1).strip(" .,-")
        stop = {"entregar", "de", "en", "el", "la", "un", "una", "hoy", "mañana", "tarde", "siesta"}
        if candidate.lower().split()[0] not in stop:
            return candidate.title()
    return ""


def _extract_address(text: str) -> str:
    # Try explicit street + number pattern first
    street_re = re.compile(
        r"\b((?:av\.?|avenida|bv\.?|boulevard|bulevar|calle|ruta|camino|pasaje|pje\.?)\s+[a-záéíóúñ0-9\.\s]{2,45}?\s+\d{1,5}(?:\s*(?:piso|depto|dpto|dto|pb|manzana|mz|lote|lt|casa|torre)\s*[a-z0-9]+)*)",
        re.I,
    )
    m = street_re.search(text)
    if m:
        return m.group(1).strip(" ,.-")

    # Generic "Street Name 1234"
    generic_re = re.compile(
        r"\b([A-ZÁÉÍÓÚÑa-záéíóúñ][a-záéíóúñ\.]+(?:\s+[A-ZÁÉÍÓÚÑa-záéíóúñ][a-záéíóúñ\.]+){0,3}\s+\d{2,5}(?:\s*(?:piso|depto|dpto|dto|pb)\s*[a-z0-9]+)*)"
    )
    for gm in generic_re.finditer(text):
        cand = gm.group(1).strip(" ,.-")
        low = cand.lower()
        if any(bad in low for bad in ("cobra", "efectivo", "pesos", "mil", "entre", "hasta", "antes", "horas", "tel", "cel")):
            continue
        return cand

    # Fallback: first clause before comma/time/customer keywords
    first = re.split(r"(?:,|;|\bde\s+\d{1,2}\s+a\b|\bentre\s+\d{1,2}\b|\bcliente\b|\bcobra\b|\bperfil\b)", text, maxsplit=1, flags=re.I)[0]
    return first.strip(" ,.-")[:120]


def _split_multi_orders(text: str) -> list[str]:
    cleaned = text.strip()
    if not cleaned:
        return []
    # Split on newlines or explicit separators like "otro pedido", "segundo pedido", "y después"
    parts = re.split(
        r"\n+|(?:\.\s+(?=(?:y\s+)?(?:otro|otra|segundo|tercero|despu[eé]s|luego|tambi[eé]n|av\.?|avenida|bv\.?|calle)))|(?:;\s+)|(?:\s+y\s+despu[eé]s\s+)",
        cleaned,
        flags=re.I,
    )
    result = [p.strip(" .-;") for p in parts if len(p.strip(" .-;")) >= 6]
    return result or [cleaned]


def parse_deliveries_heuristic(text: str, known_profiles: list[str] | None = None, default_date: str = "") -> list[dict]:
    known_profiles = known_profiles or []
    target_date = default_date or today_cordoba()
    chunks = _split_multi_orders(text)
    items = []
    for chunk in chunks:
        tf, tt, slot = _extract_time_window(chunk)
        amount, pay_status = _extract_amount(chunk)
        phone = _extract_phone(chunk)
        locality = _extract_locality(chunk)
        fb_profile = _extract_facebook_profile(chunk, known_profiles)
        customer_name = _extract_customer_name(chunk)
        address = _extract_address(chunk)
        if not address:
            continue
        items.append(
            {
                "delivery_date": target_date,
                "address_raw": address,
                "locality": locality,
                "time_from": tf,
                "time_to": tt,
                "time_slot": slot,
                "customer_name": customer_name,
                "customer_phone": phone,
                "facebook_profile": fb_profile,
                "product_summary": "",
                "amount_ars": amount,
                "payment_status": pay_status,
                "notes": chunk if chunk != address else "",
            }
        )
    return items


def _call_gemini_parse(text: str, settings: dict, default_date: str) -> list[dict] | None:
    api_key = (settings.get("ai_api_key") or "").strip()
    if not api_key:
        return None
    model = (settings.get("ai_model") or "gemini-2.5-flash").strip()
    prompt = (
        "Sos un asistente de logística para repartos en Córdoba Capital y Gran Córdoba (Argentina). "
        "El repartidor dicta o escribe uno o varios pedidos de Facebook Marketplace. "
        f"Fecha por defecto: {default_date}. "
        "Si menciona desde qué perfil o cuenta de Facebook se vendió (ej. 'perfil Córdoba Hogar', 'face Juan'), extraelo en facebook_profile.\n"
        "Devolvé SOLO un JSON válido con formato:\n"
        '{"deliveries":[{"delivery_date":"YYYY-MM-DD","address_raw":"calle y altura","locality":"Córdoba o localidad Gran Córdoba",'
        '"time_from":"HH:MM o vacío","time_to":"HH:MM o vacío","time_slot":"manana|siesta|tarde|noche|cualquiera",'
        '"customer_name":"","customer_phone":"","facebook_profile":"","product_summary":"","amount_ars":0,'
        '"payment_status":"contra_entrega|transferencia|pagado","notes":""}]}\n'
        f"Texto del repartidor:\n{text}"
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        raw_txt = body["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(raw_txt)
        items = parsed.get("deliveries")
        if isinstance(items, list) and items:
            return items
    except Exception:
        return None
    return None


def _call_openai_parse(text: str, settings: dict, default_date: str, is_chat: bool = False) -> list[dict] | None:
    api_key = (settings.get("ai_api_key") or "").strip()
    if not api_key:
        return None
    model = (settings.get("ai_model") or "gpt-4o-mini").strip()
    if "gemini" in model.lower():
        model = "gpt-4o-mini"
    mode_rule = (
        "El texto es un CHAT COMPLETO de una sola venta (Facebook Marketplace / WhatsApp). "
        "Descartá saludos y charla irrelevante, priorizá siempre la ÚLTIMA dirección, horario, producto y monto acordados, "
        "y devolvé EXACTAMENTE 1 sola entrega en el array."
        if is_chat
        else "Si el texto es un chat/conversación de una sola venta con varias líneas, devolvé 1 sola entrega con el último acuerdo. "
        "Si es una lista o dictado con varias direcciones distintas de entrega, devolvé una entrega por cada dirección."
    )
    prompt = (
        "Extraé entregas de reparto en Córdoba Capital y Gran Córdoba (Argentina) en JSON estricto.\n"
        f"{mode_rule}\n"
        f"Fecha por defecto: {default_date}. Extraé el perfil de Facebook si se menciona, el nombre/teléfono del comprador, "
        "el producto acordado, el monto final en ARS y si ya pagó, transfiere o cobra contra entrega.\n"
        'Formato exacto: {"deliveries":[{"delivery_date":"YYYY-MM-DD","address_raw":"","locality":"Córdoba",'
        '"time_from":"","time_to":"","time_slot":"manana|siesta|tarde|noche|cualquiera","customer_name":"",'
        '"customer_phone":"","facebook_profile":"","product_summary":"","amount_ars":0,'
        '"payment_status":"contra_entrega|transferencia|pagado","notes":""}]}'
    )
    payload = {
        "model": model,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": text},
        ],
        "temperature": 0.1,
    }
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        raw_txt = body["choices"][0]["message"]["content"]
        parsed = json.loads(raw_txt)
        items = parsed.get("deliveries")
        if isinstance(items, list) and items:
            return items
    except Exception:
        return None
    return None


def parse_deliveries_from_text(
    text: str,
    settings: dict,
    default_date: str = "",
    is_chat: bool = False,
) -> tuple[list[dict], str]:
    target_date = default_date or today_cordoba()
    provider = (settings.get("ai_provider") or "gemini").lower()
    items = None
    used_engine = "heuristic"

    if settings.get("ai_api_key"):
        if provider == "openai":
            items = _call_openai_parse(text, settings, target_date, is_chat=is_chat)
            if items:
                used_engine = "openai"
        else:
            items = _call_gemini_parse(text, settings, target_date)
            if items:
                used_engine = "gemini"

    if not items:
        source_text = " ".join(text.splitlines()) if is_chat else text
        items = parse_deliveries_heuristic(
            source_text,
            known_profiles=settings.get("facebook_profiles") or [],
            default_date=target_date,
        )
        if is_chat and len(items) > 1:
            items = items[:1]
        used_engine = "heuristic"

    normalized = []
    for item in items:
        addr = (item.get("address_raw") or "").strip()
        if not addr:
            continue
        tf = (item.get("time_from") or "").strip()
        tt = (item.get("time_to") or "").strip()
        slot = (item.get("time_slot") or "").strip() or infer_time_slot(tf, tt, text)
        normalized.append(
            {
                "delivery_date": (item.get("delivery_date") or target_date).strip(),
                "address_raw": addr,
                "locality": (item.get("locality") or "Córdoba").strip(),
                "time_from": tf,
                "time_to": tt,
                "time_slot": slot,
                "customer_name": (item.get("customer_name") or "").strip(),
                "customer_phone": (item.get("customer_phone") or "").strip(),
                "facebook_profile": (item.get("facebook_profile") or "").strip(),
                "product_summary": (item.get("product_summary") or "").strip(),
                "amount_ars": int(item.get("amount_ars") or 0),
                "payment_status": (item.get("payment_status") or "contra_entrega").strip(),
                "notes": (item.get("notes") or "").strip(),
            }
        )
    return normalized, used_engine


def _transcribe_with_openai_whisper(audio_bytes: bytes, mime_type: str, api_key: str) -> str:
    clean_mime = (mime_type or "audio/webm").split(";")[0].strip().lower()
    ext = "webm"
    if "ogg" in clean_mime or "opus" in clean_mime:
        ext = "ogg"
    elif "mp4" in clean_mime or "m4a" in clean_mime:
        ext = "m4a"
    elif "mpeg" in clean_mime or "mp3" in clean_mime:
        ext = "mp3"
    elif "wav" in clean_mime:
        ext = "wav"

    boundary = "----ArielRepartosWhisperBoundary7f9c"
    parts: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    add_field("model", "whisper-1")
    add_field("language", "es")
    add_field(
        "prompt",
        "Reparto en Córdoba Capital y Gran Córdoba, Argentina: Av. Colón, Rafael Núñez, Chacabuco, Nueva Córdoba, Villa Allende, La Calera, Carlos Paz, Alta Gracia, Mendiolaza, Río Ceballos.",
    )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="audio.{ext}"\r\n'
        f"Content-Type: {clean_mime}\r\n\r\n".encode("utf-8")
        + audio_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    body = b"".join(parts)
    req = urllib.request.Request(
        "https://api.openai.com/v1/audio/transcriptions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return (data.get("text") or "").strip()


def transcribe_audio_bytes(audio_bytes: bytes, mime_type: str, settings: dict) -> tuple[str, str]:
    """Transcribe audio bytes (ogg/webm/m4a/wav) to Spanish text."""
    api_key = (settings.get("ai_api_key") or "").strip()
    provider = (settings.get("ai_provider") or "gemini").lower()

    # 1. OpenAI Whisper transcription (when provider is openai)
    if api_key and provider == "openai":
        try:
            txt = _transcribe_with_openai_whisper(audio_bytes, mime_type, api_key)
            if txt:
                return txt, "openai-whisper"
        except Exception:
            pass

    # 2. Gemini native multimodal audio transcription (no ffmpeg needed!)
    if api_key and provider == "gemini":
        model = (settings.get("ai_model") or "gemini-2.5-flash").strip()
        clean_mime = (mime_type or "audio/ogg").split(";")[0].strip()
        b64 = base64.b64encode(audio_bytes).decode("ascii")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": (
                                "Transcribí exactamente este audio en español de Argentina (Córdoba). "
                                "Devolvé únicamente el texto transcripto, respetando direcciones, alturas y horarios."
                            )
                        },
                        {"inlineData": {"mimeType": clean_mime, "data": b64}},
                    ]
                }
            ],
            "generationConfig": {"temperature": 0.0},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            txt = body["candidates"][0]["content"]["parts"][0]["text"].strip()
            if txt:
                return txt, "gemini-audio"
        except Exception:
            pass

    # 2. Fallback: convert to WAV with ffmpeg + SpeechRecognition (es-AR)
    ext = ".ogg"
    if "webm" in (mime_type or "").lower():
        ext = ".webm"
    elif "mp4" in (mime_type or "").lower() or "m4a" in (mime_type or "").lower():
        ext = ".m4a"
    elif "wav" in (mime_type or "").lower():
        ext = ".wav"

    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, "input" + ext)
        wav_path = os.path.join(tmpdir, "audio.wav")
        with open(in_path, "wb") as f:
            f.write(audio_bytes)
        if ext == ".wav":
            wav_path = in_path
        else:
            proc = subprocess.run(
                ["ffmpeg", "-y", "-i", in_path, "-ar", "16000", "-ac", "1", wav_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
            )
            if proc.returncode != 0:
                raise RuntimeError("No se pudo convertir el audio (ffmpeg no disponible o formato inválido).")

        import speech_recognition as sr

        recognizer = sr.Recognizer()
        with sr.AudioFile(wav_path) as source:
            audio_data = recognizer.record(source)
        text = recognizer.recognize_google(audio_data, language="es-AR")
        return text.strip(), "google-speech-free"
