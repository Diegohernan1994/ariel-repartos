# Ariel Repartos (Córdoba Capital y Gran Córdoba)

Aplicación liviana para gestionar entregas de ventas por perfiles de Facebook Marketplace:
- Carga rápida de direcciones y horarios por **dictado de voz** en el navegador (Web Speech API + grabación de audio para iPhone/Safari) o por **notas de voz en Telegram**.
- Geocodificación acotada a **Córdoba Capital y alrededores** (Google Maps Geocoding API opcional + fallback gratuito con OpenStreetMap Nominatim y caché en SQLite).
- Optimización automática del recorrido **respetando franjas horarias** (Mañana / Siesta / Tarde / Noche) y división en tramos listos para abrir en **Google Maps**.

## Asistente

El inicio permite hablar o escribir. Probá con «Próxima parada», «¿Cuánto le cobro?» y «Pasame su link». El botón **+** abre las acciones de reparto y el formulario de carga. La conversación se conserva al cambiar de sección y se borra al elegir otro día o iniciar una conversación nueva.

Los pedidos de Maps, los resúmenes y las acciones habituales funcionan en modo local. Para consultas con OpenAI, configurá `OPENAI_API_KEY` en el entorno del servicio y volvé a desplegar. El modelo predeterminado es `gpt-4o-mini`. En **Ajustes** podés comprobar el proveedor, el modelo y si hay una clave configurada. Una clave guardada en la base de datos tiene prioridad sobre las variables de entorno.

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
