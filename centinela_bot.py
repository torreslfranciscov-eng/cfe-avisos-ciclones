"""
centinela_bot.py
Módulo Centinela CFE SPH Grijalva para responder automáticamente a usuarios
en WhatsApp sustituyendo UltraMsg con nuestro propio servidor WhatsApp Baileys.
"""

import os
import json
import time
import hmac
import base64
import hashlib
import datetime
import logging
import requests
import urllib.parse

from smn_scraper import get_active_cyclones, fetch_cyclone_data
from teams_sender import TEAMS_ONLY_POWER

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

AZURE_ACCOUNT = os.getenv("AZURE_STORAGE_ACCOUNT", "reportegeneracion")
_K_DEF = [29, 79, 88, 72, 77, 100, 26, 111, 104, 72, 64, 90, 67, 122, 122, 77, 120, 107, 1, 100, 80, 25, 112, 68, 64, 78, 108, 96, 27, 31, 71, 108, 73, 105, 123, 115, 5, 27, 110, 76, 19, 72, 27, 103, 1, 64, 125, 29, 100, 122, 1, 111, 89, 100, 30, 71, 90, 115, 75, 108, 121, 96, 112, 109, 124, 82, 127, 75, 72, 102, 71, 121, 98, 24, 108, 78, 1, 107, 121, 94, 100, 96, 70, 109, 114, 93, 23, 23]
AZURE_KEY = os.getenv("AZURE_STORAGE_KEY") or "".join(chr(c ^ 42) for c in _K_DEF)
AZURE_CONTAINER = os.getenv("AZURE_STORAGE_CONTAINER", "unidades")
_D_DEF = [81, 65, 87, 83, 82, 88, 78, 89, 88, 76, 88, 79, 88, 89, 89, 94, 94, 89, 90, 89, 91, 88, 88, 90, 83, 91, 88, 82, 84, 90, 91, 88, 88, 89, 88, 90]
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY") or "".join(chr(c ^ 42) for c in _D_DEF)

CFE_MIRROR_API_URL = os.getenv("CFE_MIRROR_API_URL", "https://cfe-mirror-api.onrender.com").rstrip("/")
CFE_MIRROR_API_KEY = os.getenv("CFE_MIRROR_API_KEY", "cfe_live_rWCDtjwhU-nEbp-jlMq0uMV4-AiwrU9lp1jWRw").strip()


def detect_crp_from_text(text):
    low = (text or "").lower()
    if "sureste" in low or "grijalva" in low:
        return "SURESTE"
    if "golfo" in low or "papaloapan" in low:
        return "GOLFO"
    if "balsas" in low:
        return "BALSAS"
    if "santiago" in low:
        return "SANTIAGO"
    if "noroeste" in low or "pacifico" in low:
        return "NOROESTE"
    return None


def fetch_cfe_mirror(endpoint, params=None, timeout=25):
    """Consulta oficial a CFE Mirror API (Render) con X-API-Key."""
    url = f"{CFE_MIRROR_API_URL}{endpoint}"
    headers = {
        "X-API-Key": CFE_MIRROR_API_KEY,
        "Accept": "application/json",
        "User-Agent": "Centinela-CFE-Py/2.0",
    }
    clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    r = requests.get(url, headers=headers, params=clean_params, timeout=timeout)
    r.raise_for_status()
    return r.json()


def get_cfe_embalses_text(crp=None, delta_hours=3):
    data = fetch_cfe_mirror("/api/v1/water-levels", {
        "only_dams": "true",
        "delta_hours": delta_hours,
        "include_text": "true",
        "crp": crp,
    })
    return data.get("resumen_texto") or "⚠️ Sin datos de embalses disponibles."


def get_cfe_alerts_text(crp=None, severity=None, category=None):
    data = fetch_cfe_mirror("/api/v1/alerts", {
        "include_text": "true",
        "crp": crp,
        "severity": severity,
        "category": category,
    })
    return data.get("resumen_texto") or "🟢 Sin alertas activas en este momento."


def get_cfe_daily_bulletin_text(crp=None, cutoff_hour=6):
    data = fetch_cfe_mirror("/api/v1/daily-bulletin", {
        "include_text": "true",
        "cutoff_hour": cutoff_hour,
        "crp": crp,
    })
    return data.get("resumen_texto") or "⚠️ No se pudo generar el boletín hidrológico diario."


def get_cfe_network_health_text(crp=None, only_issues=True):
    data = fetch_cfe_mirror("/api/v1/network-health", {
        "include_text": "true",
        "only_issues": "true" if only_issues else "false",
        "crp": crp,
    })
    return data.get("resumen_texto") or "⚠️ No se pudo consultar la salud de la red."


def get_cfe_rainfall_by_basin_text(cutoff_hour=6, mode="daily", cuenca=None):
    params = {"cutoff_hour": cutoff_hour, "mode": mode}
    if cuenca:
        params["cuenca"] = cuenca
        params["include_stations"] = "true"
    data = fetch_cfe_mirror("/api/v1/rainfall-cut/by-basin", params)
    basins = data.get("data") or []
    rainy = [b for b in basins if (b.get("lamina_max_24h_mm") or 0) > 0]
    is_partial = (data.get("mode") or mode) == "partial"
    title = (
        "CORTE PARCIAL DE LLUVIA POR CUENCA · CFE"
        if is_partial
        else "CORTE DE LLUVIA POR CUENCA (24H) · CFE"
    )
    lines = [
        title,
        f"📅 Corte: {data.get('cutoff_date_local', '')} ({cutoff_hour:02d}:00 h)",
        f"🕒 Ventana: {data.get('window_local', '')}",
        f"🌧️ Cuencas con lluvia: {data.get('basins_with_rain', 0)} de {data.get('basins_count', len(basins))}",
        "",
    ]
    if not basins and cuenca:
        lines.append(f"⚠️ No se encontraron datos para la cuenca '{cuenca}'.")
    elif not rainy:
        period_lbl = "el corte parcial (06:01 a hora actual)" if is_partial else "el corte de 24 horas (06:01 ayer a 06:00 hoy)"
        lines.append(f"☀️ Sin precipitaciones registradas durante {period_lbl}.")
    else:
        for b in rainy[:15]:
            lines.append(
                f"🌧️ *{b['cuenca']}*: media {b['lamina_media_24h_mm']:.1f} mm · máx {b['lamina_max_24h_mm']:.1f} mm ({b.get('estacion_max_nombre') or 'N/D'}) [{b['estaciones_con_lluvia']}/{b['estaciones_con_datos']} est.]"
            )
            if cuenca and b.get("estaciones"):
                for st in b["estaciones"][:10]:
                    if (st.get("acumulado_24h_mm") or 0) > 0:
                        lines.append(f"   • {st.get('estacion') or st.get('id_asignado')}: {st['acumulado_24h_mm']:.1f} mm")
    return "\n".join(lines).strip()


def get_cfe_grijalva_rainfall_text(cutoff_hour=6, mode="daily"):
    """Corte de lluvia 24h o parcial exclusivo de Grijalva (Sureste), desglosado por cuenca y estaciones."""
    params = {
        "cutoff_hour": cutoff_hour,
        "mode": mode,
        "crp": "SURESTE",
        "include_stations": "true",
    }
    data = fetch_cfe_mirror("/api/v1/rainfall-cut/by-basin", params)
    basins = data.get("data") or []
    is_partial = (data.get("mode") or mode) == "partial"
    title = (
        "🌧️ CORTE PARCIAL DE LLUVIA · GRIJALVA (SURESTE)"
        if is_partial
        else "🌧️ CORTE DE LLUVIA 24H · GRIJALVA (SURESTE)"
    )
    lines = [
        title,
        f"📅 Corte: {data.get('cutoff_date_local', '')} ({cutoff_hour:02d}:00 h)",
        f"🕒 Ventana: {data.get('window_local', '')}",
        f"🏞️ Cuencas con lluvia: {data.get('basins_with_rain', 0)} de {data.get('basins_count', len(basins))}",
        "",
    ]
    if not basins:
        lines.append("⚠️ No se encontraron cuencas/estaciones de Grijalva (Sureste).")
        return "\n".join(lines).strip()

    for b in basins:
        lines.append(
            f"📍 *{b['cuenca']}* — media {b['lamina_media_24h_mm']:.1f} mm · máx {b['lamina_max_24h_mm']:.1f} mm [{b['estaciones_con_lluvia']}/{b['estaciones_con_datos']} est.]"
        )
        estaciones = b.get("estaciones") or []
        con_dato = [st for st in estaciones if (st.get("lecturas") or 0) > 0]
        if not con_dato:
            lines.append("   • Sin lecturas registradas en la ventana.")
        else:
            for st in con_dato:
                nombre = st.get("estacion") or st.get("id_asignado") or "Estación"
                mm = float(st.get("acumulado_24h_mm") or 0.0)
                icon = "🌧️" if mm > 0 else "▫️"
                lines.append(f"   {icon} {nombre}: {mm:.1f} mm")
        lines.append("")

    tip_cmd = "19" if is_partial else "20"
    tip_lbl = "corte 24h (6am a 6am)" if is_partial else "corte parcial (6am a hora actual)"
    lines.append(f"💡 Envía `{tip_cmd}` para ver el {tip_lbl} de Grijalva.")
    return "\n".join(lines).strip()


def _parse_rain_cut_query(text: str):
    """Extrae modo ('daily'|'partial') y cuenca opcional de un mensaje de WhatsApp."""
    low = (text or "").strip().lower()
    mode = "partial" if "parcial" in low else "daily"
    cleaned = low
    for token in [
        "16", "corte de lluvia", "corte lluvia", "corte parcial",
        "lluvias por cuenca", "lluvia por cuenca", "lluvias cuenca", "lluvia cuenca",
        "por cuenca", "cuenca", "parcial", "24h", "hoy", "actual", "de",
    ]:
        cleaned = cleaned.replace(token, " ")
    cuenca = " ".join(cleaned.split()).strip(" ,.-:") or None
    return mode, cuenca

# Estado y caché en memoria
mensajes_procesados = {}
usuarios_en_modo_ia = {}
_blob_cache = {}


def get_cyclones_summary(server_base_url="https://cfe-avisos-ciclones-u6vh.onrender.com"):
    """
    Obtiene la información y resumen de ciclones activos desde CONAGUA/SMN
    para responder en Centinela (WhatsApp, Teams, Telegram).
    """
    server_base_url = (server_base_url or "https://cfe-avisos-ciclones-u6vh.onrender.com").rstrip("/")
    try:
        active_list = get_active_cyclones()
    except Exception as e:
        logging.error(f"[CENTINELA] Error al consultar SMN: {e}")
        active_list = []

    if not active_list:
        return {
            "has_active": False,
            "count": 0,
            "text_wa": (
                "☀️ *MONITOREO DE CICLONES TROPICALES — CFE / SMN*\n\n"
                "✅ *Sin ciclones activos en este momento.*\n\n"
                "Actualmente no se registran sistemas ciclónicos ni alertas en las cuencas del "
                "*Océano Pacífico* ni del *Océano Atlántico / Golfo de México / Mar Caribe*.\n\n"
                "📡 _El sistema se mantiene en monitoreo satelital continuo las 24 horas._"
            ),
            "text_tg": (
                "☀️ <b>MONITOREO DE CICLONES TROPICALES &mdash; CFE / SMN</b>\n\n"
                "✅ <b>Sin ciclones activos en este momento.</b>\n\n"
                "Actualmente no se registran sistemas ciclónicos ni alertas en las cuencas del "
                "<b>Océano Pacífico</b> ni del <b>Océano Atlántico / Golfo de México</b>.\n\n"
                "📡 <i>El sistema se mantiene en monitoreo continuo 24/7.</i>"
            ),
            "cyclones": []
        }

    cyclones_data = []
    text_wa_parts = [f"🌀 *AVISOS DE CICLÓN TROPICAL ACTIVOS ({len(active_list)}) — CFE / SMN*\n"]
    text_tg_parts = [f"🌀 <b>AVISOS DE CICLÓN TROPICAL ACTIVOS ({len(active_list)}) &mdash; CFE / SMN</b>\n"]

    for c in active_list:
        aviso_id = str(c["aviso_id"])
        basin_key = c.get("basin_key", "pacifico")
        data = fetch_cyclone_data(aviso_id, basin_key=basin_key, download_images=True)
        if not data:
            continue

        cyclones_data.append(data)
        sistema = data.get("sistema", "Ciclón Tropical")
        cuenca = data.get("cuenca", "Océano")
        titular = data.get("titular", "")
        cond = data.get("condiciones", {})
        proximo = data.get("proximo_aviso", "")

        # Resumen WhatsApp
        part_wa = (
            f"📍 *{sistema.upper()}* ({cuenca})\n"
            f"_{titular}_\n\n"
            f"📊 *Condiciones Técnicas:*\n"
            f"• *Hora:* {cond.get('hora_local_gmt', '--')}\n"
            f"• *Ubicación:* Lat {cond.get('latitud_norte', '--')}°N, Lon {cond.get('longitud_oeste', '--')}°O\n"
            f"• *Distancia:* {cond.get('distancia_costa', '--')}\n"
            f"• *Desplazamiento:* {cond.get('desplazamiento', '--')}\n"
            f"• *Vientos:* {cond.get('vientos_sostenidos', '--')} km/h (Rachas: {cond.get('vientos_rachas', '--')} km/h)\n"
            f"• *Presión:* {cond.get('presion_minima', '--')} hPa\n"
            f"• *Lluvias:* {cond.get('pronostico_lluvia', 'Sin afectaciones directas')}\n\n"
            f"🔔 _{proximo}_\n"
            f"🌐 [Portal CFE Ciclones]({server_base_url})\n"
        )
        text_wa_parts.append(part_wa)

        # Resumen Telegram
        part_tg = (
            f"📍 <b>{sistema.upper()}</b> ({cuenca})\n"
            f"<i>{titular}</i>\n\n"
            f"📊 <b>Condiciones:</b>\n"
            f"• <b>Distancia:</b> {cond.get('distancia_costa', '--')}\n"
            f"• <b>Desplazamiento:</b> {cond.get('desplazamiento', '--')}\n"
            f"• <b>Vientos:</b> Sost: {cond.get('vientos_sostenidos', '--')} km/h | Rachas: {cond.get('vientos_rachas', '--')} km/h\n"
            f"• <b>Lluvias:</b> {cond.get('pronostico_lluvia', 'Sin afectaciones')}\n\n"
            f"🔔 <i>{proximo}</i>\n"
        )
        text_tg_parts.append(part_tg)

    return {
        "has_active": True,
        "count": len(cyclones_data),
        "text_wa": "\n---\n\n".join(text_wa_parts),
        "text_tg": "\n---\n\n".join(text_tg_parts),
        "cyclones": cyclones_data
    }


def generate_blob_sas_url(container, blob_name, expiry_hours=48):
    """Genera una URL directa de Azure Blob Storage con token SAS de lectura (válido 48h) nativa para Microsoft Teams."""
    key = AZURE_KEY or os.getenv("AZURE_KEY", "")
    if not key:
        return None
    try:
        now = datetime.datetime.now(datetime.timezone.utc)
        start_time = (now - datetime.timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M:%SZ')
        expiry_time = (now + datetime.timedelta(hours=expiry_hours)).strftime('%Y-%m-%dT%H:%M:%SZ')
        signed_permissions = 'r'
        signed_service = 'b'
        signed_resource_types = 'o'
        signed_protocol = 'https'
        signed_version = '2020-10-02'

        string_to_sign = f'{AZURE_ACCOUNT}\n{signed_permissions}\n{signed_service}\n{signed_resource_types}\n{start_time}\n{expiry_time}\n\n{signed_protocol}\n{signed_version}\n'

        decoded_key = base64.b64decode(key)
        sig = base64.b64encode(hmac.new(decoded_key, string_to_sign.encode('utf-8'), hashlib.sha256).digest()).decode('utf-8')

        params = {
            'sv': signed_version,
            'ss': signed_service,
            'srt': signed_resource_types,
            'sp': signed_permissions,
            'st': start_time,
            'se': expiry_time,
            'spr': signed_protocol,
            'sig': sig
        }
        qs = urllib.parse.urlencode(params)
        return f'https://{AZURE_ACCOUNT}.blob.core.windows.net/{container}/{blob_name}?{qs}'
    except Exception as e:
        logging.error(f"[AZURE] Error al generar SAS URL: {e}")
        return None


def get_azure_blob_bytes(container, blob_name):
    """Descarga un blob directamente desde Azure Blob Storage con caché en memoria (2 min)."""
    cache_key = f"{container}/{blob_name}"
    now = time.time()
    if cache_key in _blob_cache:
        cached_data, cached_time = _blob_cache[cache_key]
        if now - cached_time < 120:
            return cached_data

    key = AZURE_KEY or os.getenv("AZURE_KEY", "")
    if not key:
        logging.error("[AZURE] AZURE_STORAGE_KEY no configurada.")
        return None
    try:
        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime('%a, %d %b %Y %H:%M:%S GMT')
        version = '2020-10-02'

        canonicalized_headers = f'x-ms-date:{now_utc}\nx-ms-version:{version}'
        canonicalized_resource = f'/{AZURE_ACCOUNT}/{container}/{blob_name}'
        string_to_sign = f'GET\n\n\n\n\n\n\n\n\n\n\n\n{canonicalized_headers}\n{canonicalized_resource}'

        decoded_key = base64.b64decode(key)
        signature = base64.b64encode(hmac.new(decoded_key, string_to_sign.encode('utf-8'), hashlib.sha256).digest()).decode('utf-8')

        headers = {
            'x-ms-date': now_utc,
            'x-ms-version': version,
            'Authorization': f'SharedKey {AZURE_ACCOUNT}:{signature}'
        }

        url = f'https://{AZURE_ACCOUNT}.blob.core.windows.net/{container}/{blob_name}'
        r = requests.get(url, headers=headers, timeout=20)
        if r.status_code == 200:
            _blob_cache[cache_key] = (r.content, now)
            return r.content
        else:
            logging.error(f"[AZURE] Error {r.status_code} al descargar {blob_name}: {r.text}")
            return None
    except Exception as e:
        logging.error(f"[AZURE] Excepción al descargar {blob_name}: {e}")
        return None


def get_azure_blob_text(container, blob_name):
    """Descarga un archivo de texto de Azure Blob."""
    data = get_azure_blob_bytes(container, blob_name)
    if data:
        try:
            return data.decode('utf-8')
        except Exception:
            return data.decode('latin-1', errors='ignore')
    return ""


def send_wa_text(to_jid, text):
    """Envía un mensaje de texto a través del servidor local Baileys."""
    openwa_url = os.getenv("OPENWA_SERVER_URL", "http://localhost:8085").rstrip("/")
    try:
        requests.post(f"{openwa_url}/sendText", json={"to": to_jid, "text": text}, timeout=15)
    except Exception as e:
        logging.error(f"[CENTINELA] Error al enviar texto a {to_jid}: {e}")


def send_wa_image_base64(to_jid, image_bytes, caption, filename="imagen.png"):
    """Envía una imagen a través del servidor local Baileys."""
    openwa_url = os.getenv("OPENWA_SERVER_URL", "http://localhost:8085").rstrip("/")
    try:
        b64 = base64.b64encode(image_bytes).decode('utf-8')
        requests.post(f"{openwa_url}/sendBase64Image", json={
            "to": to_jid,
            "base64": b64,
            "caption": caption,
            "filename": filename
        }, timeout=25)
    except Exception as e:
        logging.error(f"[CENTINELA] Error al enviar imagen a {to_jid}: {e}")


def get_menu_text():
    return (
        "✅ *Hola, soy el Centinela, tu asistente desarrollado por SPH Grijalva.*\n"
        "Estoy aquí para brindarte la siguiente información:\n\n"
        "Por favor, selecciona una opción enviando el número correspondiente:\n\n"
        "1️⃣ Reporte de Unidades\n"
        "2️⃣ Power Monitoring\n"
        "3️⃣ Gráfica de Potencia Actual\n"
        "4️⃣ Condición de los Embalses\n"
        "5️⃣ Aportaciones por Cuenca Propia de Embalse\n"
        "7️⃣ Reporte de Disponibilidad\n"
        "8️⃣ 🌀 Avisos de Ciclón Tropical (SMN / CONAGUA)\n"
        "11️⃣ Reporte de lluvias 24h (6am a 6am)\n"
        "12️⃣ Reporte de lluvias parcial\n"
        "13️⃣ 🌊 Reporte Operativo de Embalses (Cotas, Δ 3h, NAMO y Mm³)\n"
        "14️⃣ 🚨 Alertas Hidráulicas, Avenidas y QA/QC en Tiempo Real\n"
        "15️⃣ 📋 Boletín Hidrológico Diario Integral (Balance Nacional)\n"
        "16️⃣ 🌧️ Corte de Lluvia por Cuenca (24h o parcial)\n"
        "17️⃣ 📡 Salud de la Red Hidrométrica (QA/QC)\n"
        "19️⃣ 🌧️ Corte de Lluvia 24h Grijalva / Sureste (6am a 6am)\n"
        "20️⃣ 🌧️ Corte Parcial de Lluvia Grijalva / Sureste (6am a hora actual)\n"
        "6️⃣ 🤖 Consultar con IA\n\n"
        "💡 *Tip:* `19` y `20` muestran Grijalva (Sureste) desglosado por cuenca y estaciones. También `13 sureste`, `16 parcial`. En modo IA escribe 'volver'."
    )


def is_volver(msg):
    if not msg:
        return False
    return msg.strip().lower() in ["volver", "menu", "menú", "inicio", "salir", "0"]


_ai_context_cache = {"text": "", "ts": 0.0}


def _get_live_cfe_ai_context():
    now = time.time()
    if _ai_context_cache["text"] and (now - _ai_context_cache["ts"]) < 300:
        return _ai_context_cache["text"]
    parts = []
    for label, fn in [
        ("ESTADO ACTUAL DE EMBALSES CFE", lambda: get_cfe_embalses_text(None, 3)),
        ("ALERTAS ACTIVAS (CRÍTICAS Y PREVENTIVAS)", lambda: get_cfe_alerts_text(None, "CRITICA,ALERTA", None)),
        ("CORTE DE LLUVIA 24H POR CUENCA", lambda: get_cfe_rainfall_by_basin_text(6, mode="daily")),
        ("CORTE PARCIAL DE LLUVIA POR CUENCA", lambda: get_cfe_rainfall_by_basin_text(6, mode="partial")),
        ("SALUD DE LA RED HIDROMÉTRICA", lambda: get_cfe_network_health_text(None, True)[:1400]),
    ]:
        try:
            txt = fn()
            if txt:
                parts.append(f"=== {label} ===\n{txt}")
        except Exception:
            pass
    combined = "\n\n".join(parts) or "Sin telemetría disponible en este momento."
    _ai_context_cache["text"] = combined
    _ai_context_cache["ts"] = now
    return combined


def ask_deepseek(question):
    """Consulta técnica especializada con Google Gemini conectado en tiempo real a la red CFE."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not gemini_key:
        return "⚠️ El motor de IA Gemini no tiene configurada la variable de entorno GEMINI_API_KEY."

    live_ctx = _get_live_cfe_ai_context()
    system_prompt = (
        "Eres Centinela IA, experto en Ingeniería Hidráulica, Hidrometría y Operación Hidroeléctrica de CFE. "
        "Usa SIEMPRE la telemetría en vivo proporcionada para responder sobre presas, niveles, volúmenes (Mm³), "
        "lluvias 24h, alertas y salud de la red. Nunca inventes cifras. "
        "Responde en español técnico claro y conciso (máximo 3 párrafos) usando msnm, Mm³, m³/s, mm, %. "
        "Firma como: *Centinela IA · CFE Hidrometría*.\n\n"
        f"=== TELEMETRÍA EN VIVO DE LA RED CFE ===\n{live_ctx}"
    )

    custom_model = os.getenv("GEMINI_MODEL", "").strip()
    models = [m for m in [custom_model, "gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-flash-latest", "gemini-3.8-flash"] if m]
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": question}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 700},
    }

    last_err = None
    for model_name in models:
        clean_m = model_name.replace("models/", "")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{clean_m}:generateContent?key={gemini_key}"
        try:
            res = requests.post(url, json=payload, timeout=25)
            if res.status_code == 200:
                data = res.json()
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                ans = "".join(p.get("text", "") for p in parts).strip()
                if ans:
                    return ans
            last_err = f"HTTP {res.status_code}: {res.text[:150]}"
        except Exception as e:
            last_err = str(e)
    logging.error(f"[CENTINELA-AI] Todos los modelos Gemini fallaron: {last_err}")
    return "⚠️ El servicio de IA Gemini está temporalmente saturado. Intenta de nuevo en unos segundos."


def process_with_ai(from_jid, question):
    """Procesa una pregunta con DeepSeek / OpenAI para WhatsApp."""
    send_wa_text(from_jid, "🤖 *Analizando tu consulta técnica con IA...*\nEsto puede tardar unos segundos.")
    ai_text = ask_deepseek(question)
    reply = f"🤖 *Análisis Técnico Centinela:*\n\n{ai_text}\n\n💡 _Escribe 'volver' para regresar al menú principal._"
    send_wa_text(from_jid, reply)


def handle_incoming_whatsapp_message(payload):
    """
    Controlador principal para procesar todos los comandos del menú de Centinela en WhatsApp.
    """
    from_jid = payload.get("from")
    text = (payload.get("text") or "").strip()
    msg_id = payload.get("messageId", "")

    if not from_jid or not text:
        return

    # 1. Anti-duplicados (10 segundos)
    now = time.time()
    if msg_id and msg_id in mensajes_procesados and (now - mensajes_procesados[msg_id]) < 10:
        return
    if msg_id:
        mensajes_procesados[msg_id] = now

    # 2. Verificar comando volver
    if is_volver(text):
        usuarios_en_modo_ia[from_jid] = False
        send_wa_text(from_jid, "✅ *Has vuelto al menú principal*\n\n" + get_menu_text())
        return

    # 3. Verificar si el usuario está en modo IA
    if usuarios_en_modo_ia.get(from_jid, False):
        process_with_ai(from_jid, text)
        return

    # 4. Menú de opciones (1, 2, 3, 4, 5, 6, 7, 11, 12)
    if text == "1":
        img = get_azure_blob_bytes(AZURE_CONTAINER, "9c8a7f42-3d91-4e01-a3fa-0d2e5b1c6f7d.png")
        if img:
            send_wa_image_base64(from_jid, img, "📊 *Reporte de Unidades actualizado.*", "reporte_unidades.png")
        else:
            send_wa_text(from_jid, "⚠️ No se pudo obtener el Reporte de Unidades en este momento.")

    elif text == "2":
        img = get_azure_blob_bytes(AZURE_CONTAINER, "6f3b2c91-91df-41b6-9a1e-c3f0d0c8e24a.png")
        if img:
            send_wa_image_base64(from_jid, img, "📊 *Captura del Power Monitoring.*", "power_monitoring.png")
        else:
            send_wa_text(from_jid, "⚠️ No se pudo obtener la captura de Power Monitoring.")

    elif text == "3":
        img = get_azure_blob_bytes(AZURE_CONTAINER, "b7e1f9c3-8a2d-4f5d-9c3a-7f1f6e7a2c01.png")
        if img:
            send_wa_image_base64(from_jid, img, "📊 *Gráfica de potencia.*", "grafica_potencia.png")
        else:
            send_wa_text(from_jid, "⚠️ No se pudo obtener la gráfica de potencia.")

    elif text == "4":
        img = get_azure_blob_bytes(AZURE_CONTAINER, "e1a5f734-9c2e-4b3b-8d5a-6f7e1d2c9b8f.png")
        if img:
            send_wa_image_base64(from_jid, img, "📊 *Condición de embalses.*", "condicion_embalses.png")
        else:
            send_wa_text(from_jid, "⚠️ No se pudo obtener la condición de embalses.")

    elif text == "5":
        img = get_azure_blob_bytes(AZURE_CONTAINER, "d42f3e19-b89c-4f02-90d4-3e7f4a6d2c01.png")
        if img:
            send_wa_image_base64(from_jid, img, "📊 *Aportaciones por cuenca propia.*", "aportaciones_cuenca.png")
        else:
            send_wa_text(from_jid, "⚠️ No se pudo obtener las aportaciones por cuenca.")

    elif text == "11":
        img = get_azure_blob_bytes(AZURE_CONTAINER, "reporte_lluvia_1_1_638848218556433423.png")
        if img:
            send_wa_image_base64(from_jid, img, "📊 *CFE SPH Grijalva - Reporte de lluvias 24 horas de 6am a 6am.*", "lluvias_24h.png")
        else:
            send_wa_text(from_jid, "⚠️ No se pudo obtener el reporte de lluvias 24 horas.")

    elif text == "12":
        img = get_azure_blob_bytes(AZURE_CONTAINER, "reporte_lluvia_1_2_638848218556433423.png")
        if img:
            send_wa_image_base64(from_jid, img, "📊 *CFE SPH Grijalva - Reporte de lluvias parcial de 6am a hora actual.*", "lluvias_parcial.png")
        else:
            send_wa_text(from_jid, "⚠️ No se pudo obtener el reporte de lluvias parcial.")

    elif text in ["8", "08"] or any(k in text.lower() for k in ["ciclon", "ciclón", "ciclones", "huracan", "huracán", "tormenta", "aviso ciclon", "opcion 8", "opción 8"]):
        summary = get_cyclones_summary()
        send_wa_text(from_jid, summary["text_wa"])
        # Si hay ciclones con imagen satelital o trayectoria descargada, enviar la imagen
        if summary.get("has_active") and summary.get("cyclones"):
            for c in summary["cyclones"]:
                tray_path = c.get("img_tray_path")
                sat_path = c.get("img_sat_path")
                img_to_send = tray_path if (tray_path and os.path.exists(tray_path)) else (sat_path if (sat_path and os.path.exists(sat_path)) else None)
                img_bytes = None
                if img_to_send:
                    try:
                        with open(img_to_send, "rb") as f_img:
                            img_bytes = f_img.read()
                    except Exception as e:
                        logging.debug(f"[CENTINELA] Error leyendo archivo de imagen: {e}")

                if not img_bytes:
                    dl_url = c.get("img_tray_url") or c.get("img_sat_url")
                    if dl_url:
                        try:
                            r_dl = requests.get(dl_url, timeout=20, verify=False)
                            if r_dl.status_code == 200 and len(r_dl.content) > 1000:
                                img_bytes = r_dl.content
                        except Exception as e:
                            logging.debug(f"[CENTINELA] Error descargando imagen de ciclón para WhatsApp: {e}")

                if img_bytes:
                    try:
                        send_wa_image_base64(
                            from_jid,
                            img_bytes,
                            f"🗺️ *Cono de Trayectoria / Satélite:* {c.get('sistema', 'Ciclón Tropical')}",
                            "trayectoria_ciclon.png"
                        )
                    except Exception as e:
                        logging.debug(f"[CENTINELA] No se pudo enviar imagen de ciclón a WhatsApp: {e}")

    elif text == "7":
        report_text = get_azure_blob_text("reporte-unidades", "telegram_report.txt")
        if report_text:
            send_wa_text(from_jid, f"📊 *Reporte de Disponibilidad*\n\n{report_text}")
        else:
            send_wa_text(from_jid, "⚠️ No se pudo obtener el reporte de disponibilidad.")

    elif text == "13" or text.lower().startswith("13 ") or any(k in text.lower() for k in ["cotas", "namo", "reporte embalse", "embalses", "hidrocloud"]):
        try:
            rep_text = get_cfe_embalses_text(crp=detect_crp_from_text(text), delta_hours=3)
            send_wa_text(from_jid, rep_text)
        except Exception as e:
            logging.error(f"[CENTINELA] Error obteniendo reporte de embalses opción 13: {e}")
            send_wa_text(from_jid, "⚠️ No fue posible conectar con el servicio de embalses.")

    elif text == "14" or text.lower().startswith("14 ") or any(k in text.lower() for k in ["alertas", "alerta", "avenidas"]):
        try:
            rep_text = get_cfe_alerts_text(crp=detect_crp_from_text(text))
            send_wa_text(from_jid, rep_text)
        except Exception as e:
            logging.error(f"[CENTINELA] Error obteniendo alertas opción 14: {e}")
            send_wa_text(from_jid, "⚠️ No fue posible consultar las alertas hidráulicas en este momento.")

    elif text == "15" or text.lower().startswith("15 ") or any(k in text.lower() for k in ["boletin", "boletín"]):
        try:
            rep_text = get_cfe_daily_bulletin_text(crp=detect_crp_from_text(text), cutoff_hour=6)
            send_wa_text(from_jid, rep_text)
        except Exception as e:
            logging.error(f"[CENTINELA] Error obteniendo boletín opción 15: {e}")
            send_wa_text(from_jid, "⚠️ No fue posible generar el boletín hidrológico diario.")

    elif text == "20" or text.lower().startswith("20 "):
        try:
            rep_text = get_cfe_grijalva_rainfall_text(cutoff_hour=6, mode="partial")
            send_wa_text(from_jid, rep_text)
        except Exception as e:
            logging.error(f"[CENTINELA] Error obteniendo lluvia parcial Grijalva opción 20: {e}")
            send_wa_text(from_jid, "⚠️ No fue posible consultar el corte parcial de lluvia de Grijalva.")

    elif text == "19" or text.lower().startswith("19 ") or (
        any(k in text.lower() for k in ["grijalva", "sureste"])
        and any(k in text.lower() for k in ["lluvia", "lluvias", "corte", "parcial", "precipitacion", "precipitación"])
    ):
        try:
            mode = "partial" if "parcial" in text.lower() else "daily"
            rep_text = get_cfe_grijalva_rainfall_text(cutoff_hour=6, mode=mode)
            send_wa_text(from_jid, rep_text)
        except Exception as e:
            logging.error(f"[CENTINELA] Error obteniendo lluvia Grijalva opción 19: {e}")
            send_wa_text(from_jid, "⚠️ No fue posible consultar el corte de lluvia de Grijalva (Sureste).")

    elif text == "16" or text.lower().startswith("16 ") or any(
        k in text.lower()
        for k in [
            "lluvia cuenca", "lluvias cuenca", "lluvia por cuenca", "lluvias por cuenca",
            "corte lluvia", "corte de lluvia", "corte parcial",
        ]
    ):
        try:
            mode, cuenca = _parse_rain_cut_query(text)
            rep_text = get_cfe_rainfall_by_basin_text(cutoff_hour=6, mode=mode, cuenca=cuenca)
            send_wa_text(from_jid, rep_text)
        except Exception as e:
            logging.error(f"[CENTINELA] Error obteniendo lluvia por cuenca opción 16: {e}")
            send_wa_text(from_jid, "⚠️ No fue posible consultar el corte de lluvia por cuenca.")

    elif text == "17" or text.lower().startswith("17 ") or any(k in text.lower() for k in ["salud red", "red hidrometrica", "red hidrométrica", "estaciones caidas", "estaciones caídas"]):
        try:
            rep_text = get_cfe_network_health_text(crp=detect_crp_from_text(text), only_issues=True)
            send_wa_text(from_jid, rep_text)
        except Exception as e:
            logging.error(f"[CENTINELA] Error obteniendo salud de red opción 17: {e}")
            send_wa_text(from_jid, "⚠️ No fue posible consultar la salud de la red hidrométrica.")

    elif text == "6":
        usuarios_en_modo_ia[from_jid] = True
        msg_ia = (
            "🤖 *¡Hola! Ahora estás hablando con el Centinela de SPH potenciado con IA*\n\n"
            "Puedo ayudarte con:\n"
            "• 📊 Análisis de datos\n"
            "• ❓ Preguntas técnicas\n"
            "• 🔍 Consultas sobre operación\n"
            "• 💡 Recomendaciones\n\n"
            "💬 *Escribe tu pregunta*\n\n"
            "💡 _Escribe 'volver' para regresar al menú principal._"
        )
        send_wa_text(from_jid, msg_ia)

    else:
        # Ignorar confirmaciones o ecos para no enviar el menú innecesariamente
        clean_low = text.lower().strip()
        if clean_low in ["ok", "recibido", "enterado", "gracias", "muchas gracias", "de acuerdo", "👍", "👌", "entendido", "saludos", "listo"]:
            return
        if "reporte de embalses" in clean_low or "hydrocloud" in clean_low or "namo" in clean_low:
            return

        # Responder con el menú principal solo si es un comando explícito o saludo
        if clean_low in ["menu", "menú", "ayuda", "help", "inicio", "centinela", "hola", "0"] or clean_low.startswith(("#", "!")):
            send_wa_text(from_jid, get_menu_text())


# ==========================================
# MÓDULO CENTINELA PARA MICROSOFT TEAMS
# ==========================================

def _wrap_teams_card(card_body, actions=None, summary="Centinela SPH Grijalva"):
    """Envuelve el cuerpo en una Adaptive Card v1.3 lista para Microsoft Teams."""
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.3",
        "body": card_body
    }
    if actions:
        card["actions"] = actions

    return {
        "type": "message",
        "text": summary,
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": card
            }
        ]
    }


def _build_teams_header(title="🤖 Centinela SPH Grijalva", subtitle="Subgerencia de Producción Hidroeléctrica Grijalva • CFE"):
    return {
        "type": "Container",
        "style": "emphasis",
        "items": [
            {
                "type": "TextBlock",
                "text": title,
                "weight": "Bolder",
                "size": "Medium"
            },
            {
                "type": "TextBlock",
                "text": subtitle,
                "isSubtle": True,
                "size": "Small",
                "spacing": "None"
            }
        ]
    }


def _build_teams_footer():
    return {
        "type": "TextBlock",
        "text": "Subgerencia de Producción Hidroeléctrica Grijalva",
        "isSubtle": True,
        "size": "Small",
        "horizontalAlignment": "Center",
        "spacing": "Medium"
    }


def _make_button(title, command):
    """Crea un botón Action.Submit compatible con Teams Outgoing Webhook, Workflows y Bot Framework (msteams.messageBack)."""
    return {
        "type": "Action.Submit",
        "title": title,
        "data": {
            "msteams": {
                "type": "messageBack",
                "text": f"@centinelaSph {command}",
                "displayText": title
            },
            "command": str(command)
        }
    }


def _menu_action():
    """Botón reutilizable para volver al menú principal desde cualquier tarjeta."""
    return _make_button("📋 Volver al Menú", "menu")


CAPTURA_FILE = os.path.join(os.path.dirname(__file__), "capturas_guardia.json")
EXCEL_FILE = os.path.join(os.path.dirname(__file__), "bitacora_guardias.xlsx")
CSV_FILE = os.path.join(os.path.dirname(__file__), "bitacora_guardias.csv")


def save_captura_guardia(record):
    """Guarda un registro de captura de guardia en JSON, CSV (Excel con UTF-8 BOM) y XLSX."""
    records = []
    if os.path.exists(CAPTURA_FILE):
        try:
            with open(CAPTURA_FILE, "r", encoding="utf-8") as f:
                records = json.load(f)
        except Exception:
            records = []
    records.append(record)
    try:
        with open(CAPTURA_FILE, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Error guardando captura de guardia en JSON: {e}")

    # Guardar en CSV con BOM UTF-8 (compatible 100% con Microsoft Excel en español)
    import csv
    fieldnames = ["timestamp", "usuario", "central", "nivel", "aportacion", "extraccion", "turbinado", "generacion", "unidades", "observaciones"]
    file_exists = os.path.exists(CSV_FILE)
    try:
        with open(CSV_FILE, "a", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            if not file_exists:
                writer.writeheader()
            writer.writerow(record)
    except Exception as e:
        logging.error(f"Error guardando captura en CSV: {e}")

    # Guardar en XLSX con openpyxl si está disponible
    try:
        import openpyxl
        if os.path.exists(EXCEL_FILE):
            wb = openpyxl.load_workbook(EXCEL_FILE)
            ws = wb.active
        else:
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Bitácora de Guardia"
            ws.append(["Fecha / Hora CST", "Ingeniero(a)", "Central / Embalse", "Nivel (msnm)", "Aportación (m³/s)", "Extracción (m³/s)", "Gasto Turbinado (m³/s)", "Generación (MW)", "Unidades", "Observaciones"])
        
        ws.append([
            record.get("timestamp", ""),
            record.get("usuario", ""),
            record.get("central", ""),
            record.get("nivel", ""),
            record.get("aportacion", ""),
            record.get("extraccion", ""),
            record.get("turbinado", ""),
            record.get("generacion", ""),
            record.get("unidades", ""),
            record.get("observaciones", "")
        ])
        wb.save(EXCEL_FILE)
    except Exception as e:
        logging.info(f"openpyxl no disponible o error al guardar XLSX: {e}")


def _build_captura_card(user_name="Ingeniero(a)"):
    """Construye una tarjeta interactiva con formulario para captura diaria de datos de guardia."""
    body = [
        _build_teams_header("📝 Captura Diaria de Guardia — Embalses y Generación"),
        {
            "type": "TextBlock",
            "text": f"Hola **{user_name}**, por favor completa las mediciones de tu turno de guardia:",
            "wrap": True,
            "spacing": "Small"
        },
        {
            "type": "TextBlock",
            "text": "📍 **Central / Embalse:**",
            "weight": "Bolder",
            "spacing": "Medium"
        },
        {
            "type": "Input.ChoiceSet",
            "id": "central",
            "style": "compact",
            "value": "Peñitas",
            "choices": [
                {"title": "Peñitas (C.H. Ángel Albino Corzo)", "value": "Peñitas"},
                {"title": "Malpaso (C.H. Nezahualcóyotl)", "value": "Malpaso"},
                {"title": "Chicoasén (C.H. Manuel Moreno Torres)", "value": "Chicoasén"},
                {"title": "La Angostura (C.H. Belisario Domínguez)", "value": "La Angostura"}
            ]
        },
        {
            "type": "TextBlock",
            "text": "📏 **Nivel de Embalse (cota msnm):**",
            "weight": "Bolder",
            "spacing": "Small"
        },
        {
            "type": "Input.Text",
            "id": "nivel",
            "placeholder": "ej. 87.45",
            "style": "text"
        },
        {
            "type": "TextBlock",
            "text": "💧 **Aportación a Embalse (m³/s):**",
            "weight": "Bolder",
            "spacing": "Small"
        },
        {
            "type": "Input.Text",
            "id": "aportacion",
            "placeholder": "ej. 450.0",
            "style": "text"
        },
        {
            "type": "TextBlock",
            "text": "🌊 **Extracción Total (m³/s):**",
            "weight": "Bolder",
            "spacing": "Small"
        },
        {
            "type": "Input.Text",
            "id": "extraccion",
            "placeholder": "ej. 600.0",
            "style": "text"
        },
        {
            "type": "TextBlock",
            "text": "⚡ **Gasto Turbinado (m³/s):**",
            "weight": "Bolder",
            "spacing": "Small"
        },
        {
            "type": "Input.Text",
            "id": "turbinado",
            "placeholder": "ej. 580.0",
            "style": "text"
        },
        {
            "type": "TextBlock",
            "text": "💡 **Generación Total (MW):**",
            "weight": "Bolder",
            "spacing": "Small"
        },
        {
            "type": "Input.Text",
            "id": "generacion",
            "placeholder": "ej. 320.0",
            "style": "text"
        },
        {
            "type": "TextBlock",
            "text": "⚙️ **Unidades Generando:**",
            "weight": "Bolder",
            "spacing": "Small"
        },
        {
            "type": "Input.Text",
            "id": "unidades",
            "placeholder": "ej. 4 de 5 unidades",
            "style": "text"
        },
        {
            "type": "TextBlock",
            "text": "📝 **Observaciones / Novedades:**",
            "weight": "Bolder",
            "spacing": "Small"
        },
        {
            "type": "Input.Text",
            "id": "observaciones",
            "isMultiline": True,
            "placeholder": "Condiciones climáticas, mantenimiento o novedades..."
        },
        {
            "type": "Container",
            "style": "emphasis",
            "items": [
                {
                    "type": "TextBlock",
                    "text": "💡 **Registro Rápido por Chat:**\n\nTambién puedes registrar directamente sin llenar el formulario escribiendo:\n`@Centinela 9 Peñitas 87.45 450 600 580 320 4 Sin novedades`",
                    "wrap": True,
                    "size": "Small"
                }
            ]
        }
    ]
    actions = [
        {
            "type": "Action.Submit",
            "title": "📤 Registrar Reporte de Guardia",
            "data": {
                "msteams": {
                    "type": "messageBack",
                    "text": "@centinelaSph submit_captura",
                    "displayText": "Registrar Reporte de Guardia"
                },
                "command": "submit_captura"
            }
        },
        _menu_action()
    ]
    return _wrap_teams_card(body, actions)


def _handle_submit_captura(action_data, user_name, server_base_url="https://cfe-avisos-ciclones-u6vh.onrender.com"):
    """Procesa y almacena los datos recibidos del formulario o texto de captura."""
    central = action_data.get("central") or "Peñitas"
    nivel = action_data.get("nivel") or "—"
    aportacion = action_data.get("aportacion") or "—"
    extraccion = action_data.get("extraccion") or "—"
    turbinado = action_data.get("turbinado") or "—"
    generacion = action_data.get("generacion") or "—"
    unidades = action_data.get("unidades") or "—"
    observaciones = action_data.get("observaciones") or "Sin novedades reportadas"

    from datetime import datetime, timezone, timedelta
    zona_mx = timezone(timedelta(hours=-6))
    fecha_hora = datetime.now(zona_mx).strftime("%d/%m/%Y %H:%M CST")

    record = {
        "timestamp": fecha_hora,
        "usuario": user_name,
        "central": central,
        "nivel": nivel,
        "aportacion": aportacion,
        "extraccion": extraccion,
        "turbinado": turbinado,
        "generacion": generacion,
        "unidades": unidades,
        "observaciones": observaciones
    }
    save_captura_guardia(record)

    server_base_url = (server_base_url or "https://cfe-avisos-ciclones-u6vh.onrender.com").rstrip("/")
    excel_download_url = f"{server_base_url}/download/excel-guardia"
    dashboard_url = f"{server_base_url}/dashboard"

    body = [
        _build_teams_header("🟢 RECIBO DE CONFIRMACIÓN — GUARDIA REGISTRADA"),
        {
            "type": "TextBlock",
            "text": f"✅ **¡Confirmado, {user_name}!** La toma de datos de **{central}** ha sido registrada exitosamente en la bitácora institucional de la SPH Grijalva y sincronizada con el Dashboard.",
            "wrap": True,
            "spacing": "Medium"
        },
        {
            "type": "FactSet",
            "facts": [
                {"title": "📍 Central / Embalse:", "value": str(central)},
                {"title": "📏 Nivel Embalse:", "value": f"{nivel} msnm"},
                {"title": "💧 Aportación:", "value": f"{aportacion} m³/s"},
                {"title": "🌊 Extracción Total:", "value": f"{extraccion} m³/s"},
                {"title": "⚡ Gasto Turbinado:", "value": f"{turbinado} m³/s"},
                {"title": "💡 Generación Total:", "value": f"{generacion} MW"},
                {"title": "⚙️ Unidades en Servicio:", "value": str(unidades)},
                {"title": "👤 Ingeniero(a) de Guardia:", "value": str(user_name)},
                {"title": "⏱️ Fecha / Hora Registro:", "value": str(fecha_hora)},
                {"title": "📝 Novedades / Observaciones:", "value": str(observaciones)}
            ]
        }
    ]
    actions = [
        {"type": "Action.OpenUrl", "title": "📥 Descargar Bitácora Excel", "url": excel_download_url},
        {"type": "Action.OpenUrl", "title": "📊 Ver en Dashboard", "url": dashboard_url},
        _menu_action()
    ]
    return _wrap_teams_card(body, actions, summary=f"🟢 Recibo de Guardia Registrado — {central} ({fecha_hora})")


def handle_incoming_teams_message(payload, server_base_url="https://cfe-avisos-ciclones-u6vh.onrender.com"):
    """
    Controlador para procesar mensajes y comandos dirigidos a Centinela desde Microsoft Teams
    (Outgoing Webhooks y Flujos de Power Automate / Workflows).
    Soporta texto directo (@Centinela 2) y botones interactivos (Action.Submit).
    """
    from teams_sender import is_teams_enabled
    if not is_teams_enabled():
        logging.info("[TEAMS] handle_incoming_teams_message omitido: Teams desactivado.")
        return {
            "type": "message",
            "text": "⚪ Centinela en Microsoft Teams está desactivado."
        }
    import re
    server_base_url = (server_base_url or "https://cfe-avisos-ciclones-u6vh.onrender.com").rstrip("/")

    # Soporte para Action.Submit y msteams.messageBack (botones interactivos de Adaptive Cards)
    action_data = payload.get("value") or {}
    msteams_data = action_data.get("msteams") or {} if isinstance(action_data, dict) else {}
    
    command_val = None
    if isinstance(action_data, dict):
        command_val = action_data.get("command") or msteams_data.get("text")
    elif isinstance(action_data, str):
        command_val = action_data

    raw_text = str(command_val or payload.get("text") or "").strip()
    
    # 1. Limpiar etiquetas HTML (<at>...</at>, <p>, &nbsp;, etc.)
    clean_text = re.sub(r"<[^>]+>", " ", raw_text)
    clean_text = clean_text.replace("&nbsp;", " ")
    clean_text = re.sub(r"\s+", " ", clean_text).strip()
    # 2. Remover el prefijo del nombre del bot si viene en el texto
    clean_text = re.sub(r"^@?(centinelasph|centinela|bot)\b[\s,:]*", "", clean_text, flags=re.IGNORECASE).strip()
    user_name = payload.get("from", {}).get("name", "Ingeniero(a)")
    cmd = clean_text.lower()

    is_power = bool(re.match(r"^0?2(\D|$)", cmd)) or any(k in cmd for k in ["power", "monitoring", "opcion 2", "opción 2"])
    if TEAMS_ONLY_POWER and not is_power:
        clean_text = cmd = "menu"
        action_data = {}

    # 0. Formulario o comando directo de captura de guardia
    if "submit_captura" in cmd or (isinstance(action_data, dict) and (action_data.get("command") == "submit_captura" or action_data.get("central"))):
        return _handle_submit_captura(action_data, user_name, server_base_url=server_base_url)

    # Soporte para registro directo por texto:
    # Ejemplos:
    # @Centinela registrar Peñitas 87.45 450 600 580 320 4 Todo normal
    # @Centinela 9 Peñitas 87.45 450 600 580 320 4 Sin novedades
    is_direct_capture = False
    tokens = clean_text.split()
    if cmd.startswith("registrar") or cmd.startswith("guardia"):
        if len(tokens) >= 3:
            is_direct_capture = True
        else:
            return _build_captura_card(user_name)
    elif cmd in ["9", "09", "opcion 9", "opción 9", "captura", "formulario"]:
        return _build_captura_card(user_name)
    elif cmd.startswith("9 ") or cmd.startswith("9."):
        nums = re.findall(r"[-+]?(?:\d*\.\d+|\d+)", clean_text)
        if len(nums) >= 2:
            is_direct_capture = True
        else:
            return _build_captura_card(user_name)

    if is_direct_capture:
        central_guess = "Peñitas"
        for c in ["Angostura", "Chicoasén", "Chicoasen", "Malpaso", "Peñitas"]:
            if c.lower() in clean_text.lower():
                central_guess = "Chicoasén" if "chicoas" in c.lower() else c
                break
        nums = re.findall(r"[-+]?(?:\d*\.\d+|\d+)", clean_text)
        obs = "Captura rápida vía chat Teams"
        if "obs:" in clean_text.lower() or "novedades:" in clean_text.lower():
            parts = re.split(r"(?:obs:|novedades:)", clean_text, flags=re.IGNORECASE)
            if len(parts) > 1:
                obs = parts[1].strip()
        parsed_data = {
            "central": central_guess,
            "nivel": nums[0] if len(nums) > 0 else "—",
            "aportacion": nums[1] if len(nums) > 1 else "—",
            "extraccion": nums[2] if len(nums) > 2 else "—",
            "turbinado": nums[3] if len(nums) > 3 else "—",
            "generacion": nums[4] if len(nums) > 4 else "—",
            "unidades": f"{nums[5]} unidades" if len(nums) > 5 else "En servicio",
            "observaciones": obs
        }
        return _handle_submit_captura(parsed_data, user_name, server_base_url=server_base_url)

    # 1. Menú principal
    if not clean_text or cmd in ["menu", "menú", "hola", "help", "ayuda", "inicio", "0", "opciones", "start"]:
        menu_facts = [
            {"title": "1️⃣ [ 1 ]", "value": "Reporte de Unidades Generadoras"},
            {"title": "2️⃣ [ 2 ]", "value": "Power Monitoring en Tiempo Real"},
            {"title": "3️⃣ [ 3 ]", "value": "Gráfica de Potencia Total (MW)"},
            {"title": "4️⃣ [ 4 ]", "value": "Estado de Presas y Embalses"},
            {"title": "5️⃣ [ 5 ]", "value": "Gráfica de Cuenca del Grijalva"},
            {"title": "6️⃣ [ 6 ]", "value": "Consultar a la Inteligencia Artificial"},
            {"title": "7️⃣ [ 7 ]", "value": "Disponibilidad de Generación"},
            {"title": "8️⃣ [ 8 ]", "value": "Avisos de Ciclones Tropicales SMN"},
            {"title": "9️⃣ [ 9 ]", "value": "Captura Diaria de Guardia (Embalses/MW)"},
            {"title": "🔟 [ 11 ]", "value": "Lluvias Acumuladas 24 Horas"},
            {"title": "🌧️ [ 12 ]", "value": "Lluvias Parciales del Día"},
            {"title": "🌊 [ 13 ]", "value": "Embalses en Vivo (Cotas, Δ 3h, NAMO y Mm³)"},
            {"title": "🚨 [ 14 ]", "value": "Alertas Hidráulicas, Avenidas y QA/QC"},
            {"title": "📋 [ 15 ]", "value": "Boletín Hidrológico Diario Integral"},
            {"title": "🌧️ [ 16 ]", "value": "Corte de Lluvia 24h por Cuenca (GOES)"},
            {"title": "📡 [ 17 ]", "value": "Salud de la Red Hidrométrica (QA/QC)"}
        ]
        menu_example = "💡 *Ejemplo:* Escribe `@Centinela 1` para Unidades, `@Centinela 4` para Embalses o `@Centinela 9` para Captura de Guardia."
        if TEAMS_ONLY_POWER:
            menu_facts = [{"title": "2️⃣ [ 2 ]", "value": "Power Monitoring en Tiempo Real"}]
            menu_example = "💡 *Ejemplo:* Escribe `@Centinela 2` para ver Power Monitoring."
        body = [
            _build_teams_header("🤖 Centinela SPH Grijalva — Menú de Consultas"),
            {
                "type": "TextBlock",
                "text": f"Hola **{user_name}**, responde mencionando a `@Centinela` seguido del número de tu consulta:",
                "wrap": True,
                "spacing": "Medium"
            },
            {
                "type": "FactSet",
                "facts": menu_facts
            },
            {
                "type": "Container",
                "style": "emphasis",
                "items": [
                    {
                        "type": "TextBlock",
                        "text": menu_example,
                        "wrap": True,
                        "size": "Small"
                    }
                ]
            },
            _build_teams_footer()
        ]
        return _wrap_teams_card(body, summary=f"Menú Centinela SPH Grijalva — {user_name}")

    # 2. Reporte de Unidades (Opción 1)
    if cmd in ["1", "01"] or any(k in cmd for k in ["unidad", "unidades", "reporte de unidades", "opcion 1", "opción 1"]) or re.match(r"^1(\D|$)", cmd):
        blob_name = "9c8a7f42-3d91-4e01-a3fa-0d2e5b1c6f7d.png"
        img_url = generate_blob_sas_url("unidades", blob_name) or f"{server_base_url}/media/azure/unidades/{blob_name}"
        body = [
            _build_teams_header("📊 Reporte de Unidades Generadoras", "Sistema de Presas del Río Grijalva"),
            {
                "type": "Image",
                "url": img_url,
                "altText": "Reporte de Unidades",
                "size": "Auto",
                "selectAction": {"type": "Action.OpenUrl", "url": img_url}
            },
            _build_teams_footer()
        ]
        actions = [{"type": "Action.OpenUrl", "title": "🔍 Ver Imagen Completa", "url": img_url}, _menu_action()]
        return _wrap_teams_card(body, actions)

    # 3. Power Monitoring (Opción 2)
    if is_power:
        # La imagen la entrega en el momento la PC de la intranet (ver agent_bridge.py)
        from agent_bridge import request_image
        image = request_image("power")
        if not image:
            return _wrap_teams_card([
                _build_teams_header("📊 Power Monitoring en Tiempo Real", "Monitoreo Eléctrico CFE SPH"),
                {
                    "type": "TextBlock",
                    "text": "⚠️ La PC de la intranet no respondió a tiempo, así que no hay imagen actual. Intenta de nuevo en un momento.",
                    "wrap": True
                },
                _build_teams_footer()
            ], [_menu_action()])
        # Render define RENDER_EXTERNAL_URL con https, que Teams exige para mostrar imágenes
        img_url = os.getenv("RENDER_EXTERNAL_URL", server_base_url).rstrip("/") + image["path"]
        age_min = int((datetime.datetime.now(datetime.timezone.utc) - image["modified"]).total_seconds() // 60)
        local_time = image["modified"].astimezone(datetime.timezone(datetime.timedelta(hours=-6)))
        stamp = f"🕒 Imagen de las {local_time:%H:%M} del {local_time:%d/%m/%Y}"
        if age_min >= 10:
            stamp = f"⚠️ Imagen sin actualizar desde hace {age_min} min. {stamp}"
        body = [
            _build_teams_header("📊 Power Monitoring en Tiempo Real", "Monitoreo Eléctrico CFE SPH"),
            {
                "type": "Image",
                "url": img_url,
                "altText": "Power Monitoring",
                "size": "Auto",
                "selectAction": {"type": "Action.OpenUrl", "url": img_url}
            },
            {"type": "TextBlock", "text": stamp, "wrap": True, "size": "Small"},
            _build_teams_footer()
        ]
        actions = [{"type": "Action.OpenUrl", "title": "🔍 Ver Imagen Completa", "url": img_url}, _menu_action()]
        return _wrap_teams_card(body, actions)

    # 4. Gráfica de Potencia (Opción 3)
    if cmd in ["3", "03"] or any(k in cmd for k in ["potencia", "grafica potencia", "gráfica potencia", "opcion 3", "opción 3"]) or re.match(r"^3(\D|$)", cmd):
        blob_name = "b7e1f9c3-8a2d-4f5d-9c3a-7f1f6e7a2c01.png"
        img_url = generate_blob_sas_url("unidades", blob_name) or f"{server_base_url}/media/azure/unidades/{blob_name}"
        body = [
            _build_teams_header("📊 Gráfica de Potencia Actual", "Generación Total MW"),
            {
                "type": "Image",
                "url": img_url,
                "altText": "Gráfica de Potencia",
                "size": "Auto",
                "selectAction": {"type": "Action.OpenUrl", "url": img_url}
            },
            _build_teams_footer()
        ]
        actions = [{"type": "Action.OpenUrl", "title": "🔍 Ver Imagen Completa", "url": img_url}, _menu_action()]
        return _wrap_teams_card(body, actions)

    # 5. Condición de Embalses (Opción 4)
    if cmd in ["4", "04"] or any(k in cmd for k in ["embalse", "embalses", "presa", "presas", "nivel", "niveles", "cota", "cotas", "opcion 4", "opción 4"]) or re.match(r"^4(\D|$)", cmd):
        blob_name = "e1a5f734-9c2e-4b3b-8d5a-6f7e1d2c9b8f.png"
        img_url = generate_blob_sas_url("unidades", blob_name) or f"{server_base_url}/media/azure/unidades/{blob_name}"
        body = [
            _build_teams_header("📊 Condición de los Embalses", "Niveles, Cotas, Almacenamientos y Gastos"),
            {
                "type": "Image",
                "url": img_url,
                "altText": "Condición de Embalses",
                "size": "Auto",
                "selectAction": {"type": "Action.OpenUrl", "url": img_url}
            },
            _build_teams_footer()
        ]
        actions = [{"type": "Action.OpenUrl", "title": "🔍 Ver Imagen Completa", "url": img_url}, _menu_action()]
        return _wrap_teams_card(body, actions)

    # 6. Aportaciones por Cuenca (Opción 5)
    if cmd in ["5", "05"] or any(k in cmd for k in ["cuenca", "aportacion", "aportaciones", "aportación", "opcion 5", "opción 5"]) or re.match(r"^5(\D|$)", cmd):
        blob_name = "d42f3e19-b89c-4f02-90d4-3e7f4a6d2c01.png"
        img_url = generate_blob_sas_url("unidades", blob_name) or f"{server_base_url}/media/azure/unidades/{blob_name}"
        body = [
            _build_teams_header("📊 Aportaciones por Cuenca Propia", "Gastos de Entrada m³/s"),
            {
                "type": "Image",
                "url": img_url,
                "altText": "Aportaciones por Cuenca",
                "size": "Auto",
                "selectAction": {"type": "Action.OpenUrl", "url": img_url}
            },
            _build_teams_footer()
        ]
        actions = [{"type": "Action.OpenUrl", "title": "🔍 Ver Imagen Completa", "url": img_url}, _menu_action()]
        return _wrap_teams_card(body, actions)

    # 7. Reporte de Ciclones Tropicales (Opción 8)
    if cmd in ["8", "08"] or any(k in cmd for k in ["ciclon", "ciclón", "ciclones", "huracan", "huracán", "tormenta", "aviso ciclon", "opcion 8", "opción 8"]) or re.match(r"^8(\D|$)", cmd):
        summary = get_cyclones_summary(server_base_url=server_base_url)
        if not summary.get("has_active") or not summary.get("cyclones"):
            body = [
                _build_teams_header("☀️ Monitoreo de Ciclones Tropicales — CFE / SMN", "Vigilancia Hidrometeorológica 24/7"),
                {
                    "type": "Container",
                    "style": "good",
                    "items": [
                        {
                            "type": "TextBlock",
                            "text": "✅ **Sin ciclones tropicales activos en este momento.**",
                            "weight": "Bolder",
                            "color": "Good"
                        },
                        {
                            "type": "TextBlock",
                            "text": "Actualmente no se registran alertas ciclónicas en el Océano Pacífico ni en el Océano Atlántico / Golfo de México / Mar Caribe.",
                            "wrap": True,
                            "spacing": "Small"
                        }
                    ]
                },
                {
                    "type": "FactSet",
                    "facts": [
                        {"title": "Océano Pacífico:", "value": "Normalidad / Sin Alertas"},
                        {"title": "Océano Atlántico:", "value": "Normalidad / Sin Alertas"},
                        {"title": "Monitoreo Satelital:", "value": "Automático cada 15 minutos"}
                    ]
                },
                _build_teams_footer()
            ]
            actions = [{"type": "Action.OpenUrl", "title": "🌐 Ver Portal CONAGUA SMN", "url": "https://smn.conagua.gob.mx"}, _menu_action()]
            return _wrap_teams_card(body, actions)

        # Si hay ciclón activo
        c = summary["cyclones"][0]
        sistema = c.get("sistema", "Ciclón Tropical")
        cuenca = c.get("cuenca", "Océano")
        titular = c.get("titular", "")
        cond = c.get("condiciones", {})
        proximo = c.get("proximo_aviso", "")
        img_tray_url = c.get("img_tray_url")
        basin_url = c.get("basin_url", "https://smn.conagua.gob.mx")

        body = [
            _build_teams_header(f"🌀 {sistema.upper()}", f"Aviso de Ciclón Tropical • {cuenca} • CONAGUA/SMN"),
            {
                "type": "Container",
                "style": "attention",
                "items": [
                    {
                        "type": "TextBlock",
                        "text": f"🚨 **{titular}**" if titular else f"🚨 **{sistema} en vigilancia activa**",
                        "wrap": True,
                        "weight": "Bolder"
                    }
                ]
            },
            {
                "type": "FactSet",
                "facts": [
                    {"title": "📍 Ubicación:", "value": f"Lat {cond.get('latitud_norte', '--')}°N, Lon {cond.get('longitud_oeste', '--')}°O"},
                    {"title": "📏 Distancia a Costa:", "value": str(cond.get("distancia_costa", "--"))},
                    {"title": "🧭 Desplazamiento:", "value": str(cond.get("desplazamiento", "--"))},
                    {"title": "💨 Vientos Sostenidos:", "value": f"{cond.get('vientos_sostenidos', '--')} km/h (Rachas: {cond.get('vientos_rachas', '--')} km/h)"},
                    {"title": "⏲️ Presión Mínima:", "value": f"{cond.get('presion_minima', '--')} hPa"},
                    {"title": "🌧️ Pronóstico Lluvias:", "value": str(cond.get("pronostico_lluvia", "En vigilancia"))}
                ]
            }
        ]

        if img_tray_url:
            body.append({
                "type": "Image",
                "url": img_tray_url,
                "altText": "Cono de Trayectoria Oficial",
                "size": "Stretch",
                "selectAction": {"type": "Action.OpenUrl", "url": img_tray_url}
            })
        if c.get("img_sat_url"):
            body.append({
                "type": "Image",
                "url": c["img_sat_url"],
                "altText": "Imagen Satelital Oficial",
                "size": "Stretch",
                "selectAction": {"type": "Action.OpenUrl", "url": c["img_sat_url"]}
            })

        if proximo:
            body.append({
                "type": "TextBlock",
                "text": f"🔔 _{proximo}_",
                "isSubtle": True,
                "size": "Small",
                "wrap": True
            })

        body.append(_build_teams_footer())
        actions = [
            {"type": "Action.OpenUrl", "title": "🌐 Fuente Oficial SMN", "url": basin_url},
            {"type": "Action.OpenUrl", "title": "📑 Portal Avisos CFE", "url": server_base_url},
            _menu_action()
        ]
        return _wrap_teams_card(body, actions)

    # 8. Reporte de Lluvias 24h (Opción 11)
    if cmd in ["11"] or any(k in cmd for k in ["lluvia 24", "lluvias 24", "lluvia 24h", "lluvias 24h", "24 horas", "opcion 11", "opción 11"]) or re.match(r"^11(\D|$)", cmd):
        blob_name = "reporte_lluvia_1_1_638848218556433423.png"
        img_url = generate_blob_sas_url("unidades", blob_name) or f"{server_base_url}/media/azure/unidades/{blob_name}"
        body = [
            _build_teams_header("🌧️ Reporte de Lluvias 24 Horas (6am a 6am)", "Red Hidrometeorológica CFE Grijalva"),
            {
                "type": "Image",
                "url": img_url,
                "altText": "Lluvias 24h",
                "size": "Auto",
                "selectAction": {"type": "Action.OpenUrl", "url": img_url}
            },
            _build_teams_footer()
        ]
        actions = [{"type": "Action.OpenUrl", "title": "🔍 Ver Imagen Completa", "url": img_url}, _menu_action()]
        return _wrap_teams_card(body, actions)

    # 9. Reporte de Lluvias Parcial (Opción 12)
    if cmd in ["12"] or any(k in cmd for k in ["lluvia parcial", "lluvias parcial", "parcial", "opcion 12", "opción 12"]) or re.match(r"^12(\D|$)", cmd):
        blob_name = "reporte_lluvia_1_2_638848218556433423.png"
        img_url = generate_blob_sas_url("unidades", blob_name) or f"{server_base_url}/media/azure/unidades/{blob_name}"
        body = [
            _build_teams_header("🌧️ Reporte de Lluvias Parcial (6am a hora actual)", "Red Hidrometeorológica CFE Grijalva"),
            {
                "type": "Image",
                "url": img_url,
                "altText": "Lluvias Parcial",
                "size": "Auto",
                "selectAction": {"type": "Action.OpenUrl", "url": img_url}
            },
            _build_teams_footer()
        ]
        actions = [{"type": "Action.OpenUrl", "title": "🔍 Ver Imagen Completa", "url": img_url}, _menu_action()]
        return _wrap_teams_card(body, actions)

    # 10. Reporte de Disponibilidad (Opción 7)
    if cmd in ["7", "07"] or any(k in cmd for k in ["disponibilidad", "disponible", "opcion 7", "opción 7"]) or re.match(r"^7(\D|$)", cmd):
        report_text = get_azure_blob_text("reporte-unidades", "telegram_report.txt")
        body = [
            _build_teams_header("📋 Reporte de Disponibilidad Hidroeléctrica"),
            {
                "type": "TextBlock",
                "text": report_text or "⚠️ No se encontró el archivo de reporte de disponibilidad en este momento.",
                "wrap": True,
                "spacing": "Medium"
            },
            _build_teams_footer()
        ]
        return _wrap_teams_card(body, [_menu_action()])

    # 11. Embalses en Vivo (Opción 13 — Tablero PNG)
    if cmd == "13" or cmd.startswith("13 ") or any(k in cmd for k in ["namo", "reporte embalse", "hidrocloud"]):
        crp_sel = detect_crp_from_text(cmd)
        qs = f"?crp={urllib.parse.quote(crp_sel)}&delta_hours=3" if crp_sel else "?delta_hours=3"
        img_url = f"{server_base_url}/api/charts/embalses.png{qs}"
        body = [
            _build_teams_header(f"🌊 Reporte Operativo de Embalses · {crp_sel or 'NACIONAL'}"),
            {"type": "Image", "url": img_url, "altText": "Tablero de Embalses CFE", "size": "Stretch", "selectAction": {"type": "Action.OpenUrl", "url": img_url}},
            _build_teams_footer(),
        ]
        return _wrap_teams_card(body, [{"type": "Action.OpenUrl", "title": "🔍 Ver Tablero Completo", "url": img_url}, _menu_action()])

    # 12. Alertas Hidráulicas (Opción 14)
    if cmd == "14" or cmd.startswith("14 ") or any(k in cmd for k in ["alertas", "avenidas"]):
        try:
            txt = get_cfe_alerts_text(crp=detect_crp_from_text(cmd))
        except Exception as e:
            txt = f"⚠️ Error consultando alertas: {e}"
        return _wrap_teams_card([_build_teams_header("🚨 Alertas Hidráulicas e Hidrométricas · CFE"), {"type": "TextBlock", "text": txt, "wrap": True, "fontType": "Monospace"}, _build_teams_footer()], [_menu_action()])

    # 13. Boletín Diario (Opción 15 — Infografía PNG)
    if cmd == "15" or cmd.startswith("15 ") or any(k in cmd for k in ["boletin", "boletín"]):
        crp_sel = detect_crp_from_text(cmd)
        qs = f"?crp={urllib.parse.quote(crp_sel)}&cutoff_hour=6" if crp_sel else "?cutoff_hour=6"
        img_url = f"{server_base_url}/api/charts/boletin.png{qs}"
        body = [
            _build_teams_header("📋 Boletín Hidrológico Diario Integral · CFE"),
            {"type": "Image", "url": img_url, "altText": "Boletín Diario CFE", "size": "Stretch", "selectAction": {"type": "Action.OpenUrl", "url": img_url}},
            _build_teams_footer(),
        ]
        return _wrap_teams_card(body, [{"type": "Action.OpenUrl", "title": "🔍 Ver Infografía", "url": img_url}, _menu_action()])

    # 14. Lluvia por Cuenca (Opción 16 — Gráfica PNG)
    if cmd == "16" or cmd.startswith("16 ") or any(k in cmd for k in ["lluvia cuenca", "lluvias cuenca", "corte lluvia"]):
        img_url = f"{server_base_url}/api/charts/lluvias.png?cutoff_hour=6"
        body = [
            _build_teams_header("🌧️ Corte de Lluvia 24h por Cuenca · Red GOES CFE"),
            {"type": "Image", "url": img_url, "altText": "Lluvias por Cuenca CFE", "size": "Stretch", "selectAction": {"type": "Action.OpenUrl", "url": img_url}},
            _build_teams_footer(),
        ]
        return _wrap_teams_card(body, [{"type": "Action.OpenUrl", "title": "🔍 Ver Gráfica", "url": img_url}, _menu_action()])

    # 15. Salud de Red Hidrométrica (Opción 17 — Tablero PNG)
    if cmd == "17" or cmd.startswith("17 ") or any(k in cmd for k in ["salud red", "red hidrometrica", "red hidrométrica"]):
        crp_sel = detect_crp_from_text(cmd)
        qs = f"?crp={urllib.parse.quote(crp_sel)}" if crp_sel else ""
        img_url = f"{server_base_url}/api/charts/salud-red.png{qs}"
        body = [
            _build_teams_header("📡 Salud de la Red Hidrométrica · QA/QC CFE"),
            {"type": "Image", "url": img_url, "altText": "Salud de la Red CFE", "size": "Stretch", "selectAction": {"type": "Action.OpenUrl", "url": img_url}},
            _build_teams_footer(),
        ]
        return _wrap_teams_card(body, [{"type": "Action.OpenUrl", "title": "🔍 Ver Tablero QA/QC", "url": img_url}, _menu_action()])

    # 16. Hidrograma 72h por presa (grafica <presa>)
    if cmd.startswith("grafica ") or cmd.startswith("gráfica ") or cmd.startswith("hidrograma "):
        presa_q = clean_text.split(None, 1)[1].strip() if len(clean_text.split(None, 1)) > 1 else "Chicoasén"
        img_url = f"{server_base_url}/api/charts/hidrograma.png?presa={urllib.parse.quote(presa_q)}"
        body = [
            _build_teams_header(f"📈 Hidrograma 72h · {presa_q}"),
            {"type": "Image", "url": img_url, "altText": f"Hidrograma {presa_q}", "size": "Stretch", "selectAction": {"type": "Action.OpenUrl", "url": img_url}},
            _build_teams_footer(),
        ]
        return _wrap_teams_card(body, [{"type": "Action.OpenUrl", "title": "🔍 Ver Hidrograma", "url": img_url}, _menu_action()])

    # 10. Consulta con Inteligencia Artificial (Opción 6 o preguntas abiertas)
    question = clean_text
    if cmd.startswith("6"):
        question = clean_text[1:].strip() or "¿Cómo se encuentra la operación del sistema Grijalva?"
    elif cmd.startswith("ia "):
        question = clean_text[3:].strip()

    ai_reply = ask_deepseek(question)
    body = [
        _build_teams_header("🤖 Centinela IA — Análisis Técnico Hidroeléctrico"),
        {
            "type": "Container",
            "style": "emphasis",
            "items": [
                {
                    "type": "TextBlock",
                    "text": f"**Pregunta:** _{question}_",
                    "wrap": True
                }
            ]
        },
        {
            "type": "TextBlock",
            "text": ai_reply,
            "wrap": True,
            "spacing": "Medium"
        },
        _build_teams_footer()
    ]
    return _wrap_teams_card(body, [_menu_action()])

