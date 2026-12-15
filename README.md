# Ariel Repartos (Córdoba Capital y Gran Córdoba)

Aplicación liviana para gestionar entregas de ventas por perfiles de Facebook Marketplace:
- Carga rápida de direcciones y horarios por **dictado de voz** en el navegador (Web Speech API + grabación de audio para iPhone/Safari) o por **notas de voz en Telegram**.
- Geocodificación acotada a **Córdoba Capital y alrededores** (Google Maps Geocoding API opcional + fallback gratuito con OpenStreetMap Nominatim y caché en SQLite).
- Optimización automática del recorrido **respetando franjas horarias** (Mañana / Siesta / Tarde / Noche) y división en tramos listos para abrir en **Google Maps**.

## Ejecutar en local
```bash
python server.py
```
Abre `http://127.0.0.1:4568/`.

## Variables de entorno opcionales (EasyPanel / Docker)
- `PORT` (default `4568`)
- `DATA_DIR` (default `/data`)
- `GOOGLE_MAPS_API_KEY` (opcional)
- `GEMINI_API_KEY` o `OPENAI_API_KEY` (opcional, para parseo IA avanzado y transcripción multimodal)
- `TELEGRAM_BOT_TOKEN` y `TELEGRAM_ALLOWED_CHAT_IDS` (opcional, también configurables desde el panel)
