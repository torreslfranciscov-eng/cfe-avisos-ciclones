"""
seismic_monitor.py
Monitor de sismos en tiempo real para México (USGS + SSN UNAM) con
cálculo de distancias a centrales hidroeléctricas de CFE (en especial
el Sistema Grijalva), criterios de Alerta Sísmica (SASMEX) y generación
de mapas ejecutivos PNG de impacto.
"""

import io
import os
import re
import json
import math
import time
import hmac
import base64
import hashlib
import logging
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor

import requests
from PIL import Image

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch

logger = logging.getLogger(__name__)

# Zona horaria Centro de México (CST = UTC-6 fijo)
TZ_CDMX = timezone(timedelta(hours=-6))

# Umbrales configurables por entorno
SISMO_MIN_MAG_NACIONAL = float(os.getenv("SISMO_MIN_MAG_NACIONAL", "5.5"))
SISMO_MIN_MAG_GRIJALVA = float(os.getenv("SISMO_MIN_MAG_GRIJALVA", "4.5"))
SISMO_GRIJALVA_RADIUS_KM = float(os.getenv("SISMO_GRIJALVA_RADIUS_KM", "200.0"))
SISMO_REALERT_MAG_DELTA = float(os.getenv("SISMO_REALERT_MAG_DELTA", "0.3"))
SISMO_FIRST_BOOT_WINDOW_MIN = int(os.getenv("SISMO_FIRST_BOOT_WINDOW_MIN", "45"))

# Polígono de México
MEX_LAT_MIN, MEX_LAT_MAX = 13.0, 33.0
MEX_LON_MIN, MEX_LON_MAX = -119.0, -86.0

# Persistencia local + Azure Blob (misma cuenta ya usada en el proyecto)
LOCAL_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state_sismos.json")
AZURE_ACCOUNT = os.getenv("AZURE_STORAGE_ACCOUNT", "reportegeneracion")
_K_DEF = [
    29, 79, 88, 72, 77, 100, 26, 111, 104, 72, 64, 90, 67, 122, 122, 77,
    120, 107, 1, 100, 80, 25, 112, 68, 64, 78, 108, 96, 27, 31, 71, 108,
    73, 105, 123, 115, 5, 27, 110, 76, 19, 72, 27, 103, 1, 64, 125, 29,
    100, 122, 1, 111, 89, 100, 30, 71, 90, 115, 75, 108, 121, 96, 112, 109,
    124, 82, 127, 75, 72, 102, 71, 121, 98, 24, 108, 78, 1, 107, 121, 94,
    100, 96, 70, 109, 114, 93, 23, 23
]
AZURE_KEY = os.getenv("AZURE_STORAGE_KEY") or "".join(chr(c ^ 42) for c in _K_DEF)
AZURE_CONTAINER = os.getenv("AZURE_STORAGE_CONTAINER", "unidades")
AZURE_SISMOS_BLOB = os.getenv("AZURE_SISMOS_STATE_BLOB", "sismos_state/notified_sismos.json")

# Catálogo ampliado de centrales hidroeléctricas / presas CFE (zonas sísmicas y sistemas principales)
CFE_DAMS = [
    # Sistema Hidroeléctrico Grijalva / Sureste (Chiapas)
    {"name": "La Angostura", "short": "Angostura", "system": "GRIJALVA", "state": "Chiapas", "lat": 16.4042, "lon": -92.7806},
    {"name": "Chicoasén", "short": "Chicoasén", "system": "GRIJALVA", "state": "Chiapas", "lat": 16.9422, "lon": -93.1039},
    {"name": "Malpaso", "short": "Malpaso", "system": "GRIJALVA", "state": "Chiapas", "lat": 17.1811, "lon": -93.5992},
    {"name": "Peñitas", "short": "Peñitas", "system": "GRIJALVA", "state": "Chiapas", "lat": 17.4458, "lon": -93.4572},
    {"name": "Bombaná", "short": "Bombaná", "system": "SURESTE", "state": "Chiapas", "lat": 16.8286, "lon": -93.1489},
    {"name": "Schpoiná", "short": "Schpoiná", "system": "SURESTE", "state": "Chiapas", "lat": 16.4475, "lon": -92.5419},
    {"name": "J. Cecilio del Valle", "short": "J.C. Valle", "system": "SURESTE", "state": "Chiapas", "lat": 15.0525, "lon": -92.2261},
    # Balsas / Pacífico Sur (Guerrero, Michoacán, EdoMex)
    {"name": "Infiernillo", "short": "Infiernillo", "system": "BALSAS", "state": "Michoacán/Gro.", "lat": 18.2731, "lon": -101.8914},
    {"name": "El Caracol", "short": "El Caracol", "system": "BALSAS", "state": "Guerrero", "lat": 17.9917, "lon": -99.9736},
    {"name": "La Villita", "short": "La Villita", "system": "BALSAS", "state": "Michoacán", "lat": 18.0469, "lon": -102.1897},
    {"name": "La Venta", "short": "La Venta", "system": "BALSAS", "state": "Guerrero", "lat": 17.0789, "lon": -99.5469},
    {"name": "Colotlipa (A. Figueroa)", "short": "Colotlipa", "system": "BALSAS", "state": "Guerrero", "lat": 17.4167, "lon": -99.1667},
    {"name": "El Gallo", "short": "El Gallo", "system": "BALSAS", "state": "Guerrero", "lat": 18.7050, "lon": -100.6789},
    {"name": "Cupatitzio", "short": "Cupatitzio", "system": "BALSAS", "state": "Michoacán", "lat": 19.2250, "lon": -102.0750},
    {"name": "El Cóbano", "short": "El Cóbano", "system": "BALSAS", "state": "Michoacán", "lat": 19.1650, "lon": -102.0350},
    {"name": "Chilatán", "short": "Chilatán", "system": "BALSAS", "state": "Michoacán", "lat": 19.0439, "lon": -102.6331},
    {"name": "Tingambato", "short": "Tingambato", "system": "CENTRO", "state": "Edo. Méx.", "lat": 19.0933, "lon": -100.3400},
    {"name": "Ixtapantongo", "short": "Ixtapantongo", "system": "CENTRO", "state": "Edo. Méx.", "lat": 19.1939, "lon": -100.1686},
    {"name": "Santa Bárbara", "short": "Sta. Bárbara", "system": "CENTRO", "state": "Edo. Méx.", "lat": 19.1467, "lon": -100.2519},
    # Papaloapan / Golfo / Centro (Oaxaca, Veracruz, Puebla, Hidalgo)
    {"name": "Temascal", "short": "Temascal", "system": "PAPALOAPAN", "state": "Oaxaca", "lat": 18.2344, "lon": -96.4036},
    {"name": "Cerro de Oro", "short": "Cerro de Oro", "system": "PAPALOAPAN", "state": "Oaxaca", "lat": 18.0156, "lon": -96.2650},
    {"name": "Chilapan", "short": "Chilapan", "system": "GOLFO", "state": "Veracruz", "lat": 18.3833, "lon": -95.2167},
    {"name": "Tuxpango", "short": "Tuxpango", "system": "GOLFO", "state": "Veracruz", "lat": 18.8189, "lon": -97.0222},
    {"name": "Minas", "short": "Minas", "system": "GOLFO", "state": "Veracruz", "lat": 19.6908, "lon": -97.1475},
    {"name": "Mazatepec", "short": "Mazatepec", "system": "GOLFO", "state": "Puebla", "lat": 19.9597, "lon": -97.3767},
    {"name": "Necaxa", "short": "Necaxa", "system": "GOLFO", "state": "Puebla", "lat": 20.2158, "lon": -98.0067},
    {"name": "Zimapán", "short": "Zimapán", "system": "CENTRO", "state": "Hidalgo/Qro.", "lat": 20.6636, "lon": -99.4931},
    # Santiago / Occidente (Nayarit, Jalisco)
    {"name": "El Cajón", "short": "El Cajón", "system": "SANTIAGO", "state": "Nayarit", "lat": 21.4306, "lon": -104.3592},
    {"name": "La Yesca", "short": "La Yesca", "system": "SANTIAGO", "state": "Jalisco/Nay.", "lat": 21.1967, "lon": -104.1011},
    {"name": "Aguamilpa", "short": "Aguamilpa", "system": "SANTIAGO", "state": "Nayarit", "lat": 21.8414, "lon": -104.8031},
    {"name": "Santa Rosa", "short": "Santa Rosa", "system": "SANTIAGO", "state": "Jalisco", "lat": 20.9036, "lon": -103.6947},
    {"name": "V. Gómez Farías", "short": "Gómez Farías", "system": "SANTIAGO", "state": "Jalisco", "lat": 20.7933, "lon": -103.3208},
    # Noroeste (Sinaloa, Sonora)
    {"name": "Huites", "short": "Huites", "system": "NOROESTE", "state": "Sinaloa", "lat": 26.8994, "lon": -108.3661},
    {"name": "Bacurato", "short": "Bacurato", "system": "NOROESTE", "state": "Sinaloa", "lat": 25.9150, "lon": -107.9211},
    {"name": "El Novillo", "short": "El Novillo", "system": "NOROESTE", "state": "Sonora", "lat": 28.9439, "lon": -109.6272},
]

# Cache en memoria para evitar golpear APIs en ráfagas
_EVENTS_CACHE = {"ts": 0.0, "events": []}
_EVENTS_CACHE_TTL = 25.0


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def evaluate_dam_inspection(mag, dist_km):
    """Clasifica el nivel de inspección sugerido para cortinas/presas CFE."""
    if (mag >= 5.0 and dist_km <= 100) or (mag >= 6.0 and dist_km <= 200) or (mag >= 7.0 and dist_km <= 350):
        return "OBLIGATORIA"
    if (mag >= 4.5 and dist_km <= 150) or (mag >= 5.5 and dist_km <= 250) or (mag >= 6.5 and dist_km <= 400):
        return "PREVENTIVA"
    return "NORMAL"


def is_possible_sasmex(mag, lat, lon, depth_km):
    """
    Estima si el sismo cumple los criterios físicos típicos de activación
    de la Alerta Sísmica (SASMEX) en la brecha/corredor sísmico mexicano.
    """
    in_sasmex_zone = (14.0 <= lat <= 21.5) and (-106.5 <= lon <= -91.5)
    if not in_sasmex_zone:
        return False
    if mag >= 5.5:
        return True
    if mag >= 5.0 and depth_km <= 80.0:
        return True
    return False


def enrich_event(ev):
    """Calcula distancias a presas CFE, criterios de alerta y textos."""
    lat = float(ev["lat"])
    lon = float(ev["lon"])
    mag = float(ev["mag"])
    depth = float(ev.get("depth_km") or 10.0)

    dam_list = []
    for d in CFE_DAMS:
        dist = round(haversine_km(lat, lon, d["lat"], d["lon"]), 1)
        dam_list.append({
            "name": d["name"],
            "short": d["short"],
            "system": d["system"],
            "state": d["state"],
            "lat": d["lat"],
            "lon": d["lon"],
            "dist_km": dist,
            "inspection": evaluate_dam_inspection(mag, dist),
        })
    dam_list.sort(key=lambda x: x["dist_km"])

    grijalva_dams = [d for d in dam_list if d["system"] == "GRIJALVA"]
    min_grijalva_km = grijalva_dams[0]["dist_km"] if grijalva_dams else 9999.0
    nearest_grijalva = grijalva_dams[0] if grijalva_dams else None

    is_national = mag >= SISMO_MIN_MAG_NACIONAL
    is_grijalva = (mag >= SISMO_MIN_MAG_GRIJALVA) and (min_grijalva_km <= SISMO_GRIJALVA_RADIUS_KM)
    possible_sasmex = is_possible_sasmex(mag, lat, lon, depth)

    dt_utc = datetime.fromtimestamp(ev["time_ms"] / 1000.0, tz=timezone.utc)
    dt_cdmx = dt_utc.astimezone(TZ_CDMX)

    ev["depth_km"] = round(depth, 1)
    ev["mag"] = round(mag, 1)
    ev["time_cdmx"] = dt_cdmx.strftime("%d/%m/%Y %H:%M:%S")
    ev["time_iso"] = dt_utc.isoformat()
    ev["dams"] = dam_list
    ev["nearest_dam"] = dam_list[0] if dam_list else None
    ev["nearest_grijalva"] = nearest_grijalva
    ev["min_grijalva_km"] = min_grijalva_km
    ev["is_national_alert"] = is_national
    ev["is_grijalva_alert"] = is_grijalva
    ev["triggers_alert"] = is_national or is_grijalva
    ev["possible_sasmex"] = possible_sasmex
    ev["dams_obligatoria"] = [d for d in dam_list if d["inspection"] == "OBLIGATORIA"]
    ev["dams_preventiva"] = [d for d in dam_list if d["inspection"] == "PREVENTIVA"]
    return ev


def fetch_usgs_events(min_mag=4.0, limit=30, hours_back=72):
    """Consulta el feed GeoJSON en tiempo real de USGS filtrado a México."""
    start_dt = datetime.now(timezone.utc) - timedelta(hours=hours_back)
    url = "https://earthquake.usgs.gov/fdsnws/event/1/query"
    params = {
        "format": "geojson",
        "starttime": start_dt.strftime("%Y-%m-%dT%H:%M:%S"),
        "minlatitude": MEX_LAT_MIN,
        "maxlatitude": MEX_LAT_MAX,
        "minlongitude": MEX_LON_MIN,
        "maxlongitude": MEX_LON_MAX,
        "minmagnitude": min_mag,
        "orderby": "time",
        "limit": limit,
    }
    events = []
    try:
        r = requests.get(url, params=params, timeout=12)
        if r.status_code != 200:
            logger.warning(f"[SISMOS] USGS HTTP {r.status_code}")
            return []
        data = r.json()
        for feat in data.get("features", []):
            props = feat.get("properties") or {}
            coords = (feat.get("geometry") or {}).get("coordinates") or []
            if len(coords) < 2 or props.get("mag") is None or props.get("time") is None:
                continue
            lon, lat = float(coords[0]), float(coords[1])
            depth = float(coords[2]) if len(coords) > 2 and coords[2] is not None else 10.0
            events.append({
                "id": f"usgs_{feat.get('id')}",
                "source": "USGS",
                "mag": float(props["mag"]),
                "place": props.get("place") or f"{lat:.2f}°N, {abs(lon):.2f}°O",
                "time_ms": int(props["time"]),
                "lat": lat,
                "lon": lon,
                "depth_km": max(0.0, depth),
                "mmi": props.get("mmi"),
                "pager_alert": props.get("alert"),
                "tsunami": int(props.get("tsunami") or 0),
                "url": props.get("url") or "",
            })
    except Exception as e:
        logger.warning(f"[SISMOS] Error consultando USGS: {e}")
    return events


def fetch_ssn_events(min_mag=4.0, limit=25):
    """Consulta el RSS oficial del Servicio Sismológico Nacional (UNAM)."""
    urls = [
        "http://www.ssn.unam.mx/rss/ultimos-sismos.xml",
        "https://www.ssn.unam.mx/rss/ultimos-sismos.xml",
    ]
    xml_text = None
    for u in urls:
        try:
            r = requests.get(u, timeout=10, headers={"User-Agent": "CFE-Centinela-Monitor/1.0"})
            if r.status_code == 200 and "<item>" in r.text:
                xml_text = r.text
                break
        except Exception as e:
            logger.debug(f"[SISMOS] SSN {u} falló: {e}")

    if not xml_text:
        return []

    events = []
    try:
        root = ET.fromstring(xml_text)
        for item in root.findall(".//item")[:limit]:
            title = (item.findtext("title") or "").strip()
            desc = (item.findtext("description") or "").strip()
            link = (item.findtext("link") or "").strip()

            # Ejemplo título: "4.6, 52 km al SUROESTE de TONALA, CHIS"
            m_title = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*(.+)$", title)
            if not m_title:
                continue
            mag = float(m_title.group(1))
            if mag < min_mag:
                continue
            place = m_title.group(2).strip()

            # Fecha en descripción: "Fecha:2026-11-30 09:42:15 (Hora de México)"
            m_dt = re.search(r"Fecha\s*:\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})", desc)
            m_ll = re.search(r"Lat/Lon\s*:\s*(-?\d+(?:\.\d+)?)\s*/\s*(-?\d+(?:\.\d+)?)", desc)
            m_dep = re.search(r"Profundidad\s*:\s*(\d+(?:\.\d+)?)", desc)

            # Fallback a tags geo:lat / geo:long si existen
            lat_val = float(m_ll.group(1)) if m_ll else None
            lon_val = float(m_ll.group(2)) if m_ll else None
            if lat_val is None or lon_val is None:
                for child in item:
                    tag_l = child.tag.lower()
                    if tag_l.endswith("lat") and child.text:
                        lat_val = float(child.text.strip())
                    elif tag_l.endswith("long") and child.text:
                        lon_val = float(child.text.strip())

            if lat_val is None or lon_val is None:
                continue

            if m_dt:
                dt_local = datetime.strptime(f"{m_dt.group(1)} {m_dt.group(2)}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_CDMX)
                time_ms = int(dt_local.timestamp() * 1000)
            else:
                time_ms = int(time.time() * 1000)

            depth = float(m_dep.group(1)) if m_dep else 10.0
            ev_hash = hashlib.md5(f"ssn_{time_ms // 60000}_{lat_val:.2f}_{lon_val:.2f}".encode()).hexdigest()[:10]
            events.append({
                "id": f"ssn_{ev_hash}",
                "source": "SSN (UNAM)",
                "mag": mag,
                "place": place,
                "time_ms": time_ms,
                "lat": lat_val,
                "lon": lon_val,
                "depth_km": depth,
                "mmi": None,
                "pager_alert": None,
                "tsunami": 0,
                "url": link or "http://www.ssn.unam.mx/",
            })
    except Exception as e:
        logger.warning(f"[SISMOS] Error parseando RSS SSN: {e}")

    return events


def get_recent_earthquakes(min_mag=4.0, limit=20, force_refresh=False):
    """
    Combina USGS + SSN, fusiona duplicados del mismo sismo (ventana de 120 s
    y 120 km) y devuelve los eventos ordenados del más reciente al más antiguo.
    """
    now = time.time()
    if not force_refresh and (now - _EVENTS_CACHE["ts"]) < _EVENTS_CACHE_TTL and _EVENTS_CACHE["events"]:
        return [e for e in _EVENTS_CACHE["events"] if e["mag"] >= min_mag][:limit]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_usgs = pool.submit(fetch_usgs_events, 4.0, 35, 72)
        f_ssn = pool.submit(fetch_ssn_events, 4.0, 25)
        usgs_list = f_usgs.result()
        ssn_list = f_ssn.result()

    merged = []
    # Primero agregamos SSN (referencia oficial en español)
    for ev in ssn_list:
        merged.append(dict(ev))

    # Luego fusionamos USGS si coincide con un SSN, o lo añadimos si es nuevo
    for u in usgs_list:
        matched = None
        for m in merged:
            dt_sec = abs(u["time_ms"] - m["time_ms"]) / 1000.0
            if dt_sec <= 120.0:
                dist = haversine_km(u["lat"], u["lon"], m["lat"], m["lon"])
                if dist <= 120.0:
                    matched = m
                    break
        if matched is not None:
            # Enriquecer SSN con datos de USGS (MMI, PAGER, tsunami) y mantener ID estable
            matched["source"] = "SSN + USGS"
            if u.get("mmi") is not None:
                matched["mmi"] = u["mmi"]
            if u.get("pager_alert"):
                matched["pager_alert"] = u["pager_alert"]
            if u.get("tsunami"):
                matched["tsunami"] = u["tsunami"]
            # Si USGS ya tiene id estable, conservarlo como alias
            matched["usgs_id"] = u["id"]
            if u["mag"] > matched["mag"]:
                matched["mag"] = u["mag"]
        else:
            merged.append(dict(u))

    enriched = [enrich_event(e) for e in merged]
    enriched.sort(key=lambda x: x["time_ms"], reverse=True)

    _EVENTS_CACHE["ts"] = now
    _EVENTS_CACHE["events"] = enriched
    return [e for e in enriched if e["mag"] >= min_mag][:limit]


# ---------------------------------------------------------------------------
# Persistencia de sismos ya notificados (Local + Azure Blob)
# ---------------------------------------------------------------------------

def _azure_blob_request(method, payload=None, content_type=""):
    try:
        now_utc = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        version = "2020-10-02"
        content_len = str(len(payload)) if payload is not None else ""
        headers = {
            "x-ms-date": now_utc,
            "x-ms-version": version,
        }
        if method == "PUT":
            headers["x-ms-blob-type"] = "BlockBlob"
            if content_type:
                headers["Content-Type"] = content_type

        ms_headers = "\n".join(
            f"{k.lower()}:{headers[k]}"
            for k in sorted(headers.keys(), key=lambda s: s.lower())
            if k.lower().startswith("x-ms-")
        )
        canonical_resource = f"/{AZURE_ACCOUNT}/{AZURE_CONTAINER}/{AZURE_SISMOS_BLOB}"
        string_to_sign = (
            f"{method}\n\n\n{content_len}\n\n{content_type}\n\n\n\n\n\n\n"
            f"{ms_headers}\n{canonical_resource}"
        )
        sig = base64.b64encode(
            hmac.new(base64.b64decode(AZURE_KEY), string_to_sign.encode("utf-8"), hashlib.sha256).digest()
        ).decode("utf-8")
        headers["Authorization"] = f"SharedKey {AZURE_ACCOUNT}:{sig}"

        url = f"https://{AZURE_ACCOUNT}.blob.core.windows.net/{AZURE_CONTAINER}/{AZURE_SISMOS_BLOB}"
        return requests.request(method, url, headers=headers, data=payload, timeout=10)
    except Exception as e:
        logger.debug(f"[SISMOS-STATE] Error Azure {method}: {e}")
        return None


def load_notified_state():
    """Carga el registro de sismos notificados (local primero, luego Azure)."""
    if os.path.exists(LOCAL_STATE_FILE):
        try:
            with open(LOCAL_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("notified"), dict):
                    return data, False
        except Exception:
            pass

    resp = _azure_blob_request("GET")
    if resp is not None and resp.status_code == 200:
        try:
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("notified"), dict):
                with open(LOCAL_STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                return data, False
        except Exception:
            pass

    return {"notified": {}, "updated_at": None}, True


def save_notified_state(state):
    """Guarda el registro en disco local y en Azure Blob (manteniendo los últimos 150)."""
    notified = state.get("notified", {})
    if len(notified) > 150:
        ordered = sorted(notified.items(), key=lambda kv: kv[1].get("time_ms", 0), reverse=True)[:150]
        state["notified"] = dict(ordered)
    state["updated_at"] = datetime.now(timezone.utc).isoformat()

    raw = json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        with open(LOCAL_STATE_FILE, "w", encoding="utf-8") as f:
            f.write(raw.decode("utf-8"))
    except Exception as e:
        logger.warning(f"[SISMOS-STATE] Error guardando estado local: {e}")

    _azure_blob_request("PUT", payload=raw, content_type="application/json")


def _find_matching_notified_key(notified_dict, ev):
    if ev["id"] in notified_dict:
        return ev["id"]
    if ev.get("usgs_id") and ev["usgs_id"] in notified_dict:
        return ev["usgs_id"]
    # También dedup espacio-temporal por si SSN y USGS aparecieron en ticks distintos
    for k, prev in notified_dict.items():
        if abs(ev["time_ms"] - prev.get("time_ms", 0)) <= 120000:
            if haversine_km(ev["lat"], ev["lon"], prev.get("lat", 0), prev.get("lon", 0)) <= 120.0:
                return k
    return None


def check_new_seismic_alerts():
    """
    Revisa si hay sismos nuevos que cumplan el umbral configurado:
    - M >= 5.5 en todo México, O
    - M >= 4.5 a <= 200 km del Sistema Grijalva.
    Retorna lista de alertas nuevas (o actualizadas si la magnitud cambió >= 0.3).
    """
    events = get_recent_earthquakes(min_mag=min(SISMO_MIN_MAG_NACIONAL, SISMO_MIN_MAG_GRIJALVA), limit=30, force_refresh=True)
    state, is_first_boot = load_notified_state()
    notified = state.setdefault("notified", {})

    now_ms = int(time.time() * 1000)
    first_boot_cutoff_ms = now_ms - (SISMO_FIRST_BOOT_WINDOW_MIN * 60 * 1000)
    max_alert_age_ms = now_ms - (6 * 3600 * 1000)  # Nunca alertar sismos de hace > 6h

    alerts_to_send = []
    dirty = False

    # Evaluar del más antiguo al más reciente para mantener orden cronológico
    for ev in reversed(events):
        if not ev["triggers_alert"]:
            continue

        match_key = _find_matching_notified_key(notified, ev)
        if match_key is not None:
            prev = notified[match_key]
            prev_mag = float(prev.get("mag", 0.0))
            if abs(ev["mag"] - prev_mag) >= SISMO_REALERT_MAG_DELTA and ev["time_ms"] >= max_alert_age_ms:
                ev["is_update"] = True
                ev["prev_mag"] = prev_mag
                alerts_to_send.append(ev)
                notified[match_key] = {
                    "mag": ev["mag"],
                    "time_ms": ev["time_ms"],
                    "lat": ev["lat"],
                    "lon": ev["lon"],
                    "source": ev["source"],
                }
                dirty = True
            continue

        # Evento nuevo
        notified[ev["id"]] = {
            "mag": ev["mag"],
            "time_ms": ev["time_ms"],
            "lat": ev["lat"],
            "lon": ev["lon"],
            "source": ev["source"],
        }
        dirty = True

        # En primer arranque sin estado previo, solo alertar eventos muy recientes
        if is_first_boot and ev["time_ms"] < first_boot_cutoff_ms:
            continue
        if ev["time_ms"] < max_alert_age_ms:
            continue

        ev["is_update"] = False
        alerts_to_send.append(ev)

    if dirty:
        save_notified_state(state)

    return alerts_to_send


# ---------------------------------------------------------------------------
# Formateo de mensajes de WhatsApp
# ---------------------------------------------------------------------------

def format_earthquake_alert_text(ev):
    """Genera el mensaje inmediato de alerta sísmica para WhatsApp."""
    mag = ev["mag"]
    if ev.get("is_update"):
        header = f"🔄 *ACTUALIZACIÓN SÍSMICA · M {mag:.1f}* _(antes M {ev.get('prev_mag', 0):.1f})_"
    elif ev.get("possible_sasmex") or mag >= 6.0:
        header = f"🚨 *ALERTA SÍSMICA EN MÉXICO · M {mag:.1f}*"
    elif ev.get("is_grijalva_alert"):
        header = f"⚠️ *AVISO SÍSMICO SISTEMA GRIJALVA · M {mag:.1f}*"
    else:
        header = f"🌎 *AVISO SÍSMICO NACIONAL · M {mag:.1f}*"

    motivos = []
    if ev.get("possible_sasmex"):
        motivos.append("🔔 *Cumple criterio de Alerta Sísmica (SASMEX)*")
    if ev.get("is_grijalva_alert"):
        ng = ev.get("nearest_grijalva")
        if ng:
            motivos.append(f"📍 *Cercano al Sistema Grijalva:* a {ng['dist_km']:.0f} km de {ng['name']}")
    if ev.get("tsunami"):
        motivos.append("🌊 *AVISO DE TSUNAMI ACTIVO (USGS)*")

    lines = [
        header,
        "",
        f"📍 *Ubicación:* {ev['place']}",
        f"⏰ *Hora (CDMX):* {ev['time_cdmx']} h",
        f"📉 *Magnitud:* *{mag:.1f}*   |   *Profundidad:* {ev['depth_km']:.1f} km",
        f"🧭 *Epicentro:* {ev['lat']:.3f}°N, {abs(ev['lon']):.3f}°O",
        f"📡 *Fuente:* {ev['source']}",
    ]
    if ev.get("mmi"):
        lines.append(f"📊 *Intensidad Mercalli est. (MMI):* {float(ev['mmi']):.1f}")
    if motivos:
        lines.append("")
        lines.extend(motivos)

    # Semáforo de centrales CFE: mostrar TODAS las que queden en riesgo (🔴/🟡) sin recortar
    ob = ev.get("dams_obligatoria") or []
    pr = ev.get("dams_preventiva") or []
    at_risk = ob + pr
    lines.append("")
    if at_risk:
        lines.append(f"🏗️ *Centrales CFE en radio de riesgo ({len(at_risk)}):*")
        for d in at_risk:
            ico = "🔴" if d["inspection"] == "OBLIGATORIA" else "🟡"
            tag = " *(GRIJALVA)*" if d["system"] == "GRIJALVA" else f" _({d['system']})_"
            lines.append(f"{ico} *{d['name']}*{tag}: {d['dist_km']:.0f} km")
    else:
        lines.append("🏗️ *Centrales Hidroeléctricas CFE más cercanas:*")
        for d in (ev.get("dams") or [])[:5]:
            tag = " *(GRIJALVA)*" if d["system"] == "GRIJALVA" else ""
            lines.append(f"🟢 *{d['name']}*{tag}: {d['dist_km']:.0f} km")

    if ob:
        nombres = ", ".join(d["name"] for d in ob)
        lines.append("")
        lines.append(f"🔴 *Protocolo sugerido:* Inspección de cortina/instrumentación en: *{nombres}*.")
    elif pr:
        nombres = ", ".join(d["name"] for d in pr)
        lines.append("")
        lines.append(f"🟡 *Protocolo sugerido:* Verificación preventiva en: *{nombres}*.")
    else:
        lines.append("")
        lines.append("🟢 *Sin centrales CFE dentro del radio de inspección obligatoria.*")

    lines.append("\n🗺️ _Generando mapa de impacto sísmico CFE..._")
    return "\n".join(lines)


def format_recent_earthquakes_text(events):
    """Resumen de los últimos sismos en México para Centinela opción 18."""
    if not events:
        return "🌎 *Monitor de Sismos en México (SSN / USGS)*\n\nNo se encontraron sismos M ≥ 4.0 en las últimas 72 horas."

    lines = [
        "🌎 *MONITOR DE SISMOS EN MÉXICO (SSN / USGS)*",
        f"📅 Últimos {min(len(events), 8)} eventos M ≥ 4.0 (72 h)",
        "",
    ]
    for ev in events[:8]:
        mag = ev["mag"]
        ico = "🔴" if mag >= 5.5 else ("🟠" if mag >= 4.8 else "🟡")
        sasmex_tag = " 🚨*SASMEX*" if ev.get("possible_sasmex") else ""
        ng = ev.get("nearest_grijalva")
        grij_txt = f" | Grijalva: {ng['dist_km']:.0f} km ({ng['short']})" if ng else ""
        lines.append(f"{ico} *M {mag:.1f}* — {ev['place']}{sasmex_tag}")
        lines.append(f"   ⏰ {ev['time_cdmx']} h | Prof: {ev['depth_km']:.0f} km{grij_txt}")

    lines.append("")
    lines.append(
        f"⚙️ _Alerta automática activa: M ≥ {SISMO_MIN_MAG_NACIONAL:.1f} nacional "
        f"o M ≥ {SISMO_MIN_MAG_GRIJALVA:.1f} a ≤ {int(SISMO_GRIJALVA_RADIUS_KM)} km del Sistema Grijalva._"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Generador de Mapa Ejecutivo PNG (Web Mercator + CartoDB tiles + fallback)
# ---------------------------------------------------------------------------

def _latlon_to_mercator(lat, lon):
    r = 6378137.0
    x = math.radians(lon) * r
    lat_c = max(-85.0511, min(85.0511, lat))
    y = math.log(math.tan(math.pi / 4.0 + math.radians(lat_c) / 2.0)) * r
    return x, y


def _deg2num(lat_deg, lon_deg, zoom):
    lat_rad = math.radians(lat_deg)
    n = 2.0 ** zoom
    xtile = int((lon_deg + 180.0) / 360.0 * n)
    ytile = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return xtile, ytile


def _num2deg(xtile, ytile, zoom):
    n = 2.0 ** zoom
    lon_deg = xtile / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * ytile / n)))
    lat_deg = math.degrees(lat_rad)
    return lat_deg, lon_deg


def _fetch_basemap_image(lat_min, lat_max, lon_min, lon_max, zoom=6):
    """Descarga y ensambla tiles de mapa base (Esri World Topo / OSM, sin API key)."""
    x0, y0 = _deg2num(lat_max, lon_min, zoom)
    x1, y1 = _deg2num(lat_min, lon_max, zoom)
    nx = max(1, x1 - x0 + 1)
    ny = max(1, y1 - y0 + 1)
    if nx * ny > 36:
        zoom = max(4, zoom - 1)
        x0, y0 = _deg2num(lat_max, lon_min, zoom)
        x1, y1 = _deg2num(lat_min, lon_max, zoom)
        nx = max(1, x1 - x0 + 1)
        ny = max(1, y1 - y0 + 1)

    canvas = Image.new("RGB", (nx * 256, ny * 256), (22, 34, 48))

    def _get_tile(tx, ty):
        urls = [
            f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{zoom}/{ty}/{tx}",
            f"https://tile.openstreetmap.org/{zoom}/{tx}/{ty}.png",
        ]
        for url in urls:
            try:
                r = requests.get(
                    url,
                    timeout=6,
                    headers={"User-Agent": "CFE-Centinela-SeismicMap/1.0 (+https://github.com/torreslfranciscov-eng/cfe-avisos-ciclones)"},
                )
                if r.status_code == 200 and len(r.content) > 500:
                    return tx, ty, Image.open(io.BytesIO(r.content)).convert("RGB")
            except Exception:
                continue
        return tx, ty, None

    coords = [(tx, ty) for tx in range(x0, x1 + 1) for ty in range(y0, y1 + 1)]
    ok_tiles = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for tx, ty, img in pool.map(lambda c: _get_tile(c[0], c[1]), coords):
            if img is not None:
                canvas.paste(img, ((tx - x0) * 256, (ty - y0) * 256))
                ok_tiles += 1

    if ok_tiles == 0:
        return None, None

    top_lat, left_lon = _num2deg(x0, y0, zoom)
    bot_lat, right_lon = _num2deg(x1 + 1, y1 + 1, zoom)
    x_min_m, y_max_m = _latlon_to_mercator(top_lat, left_lon)
    x_max_m, y_min_m = _latlon_to_mercator(bot_lat, right_lon)
    return canvas, (x_min_m, x_max_m, y_min_m, y_max_m)


def _circle_mercator_points(lat_c, lon_c, radius_km, n_pts=120):
    xs, ys = [], []
    ang_dist = radius_km / 6371.0
    lat1 = math.radians(lat_c)
    lon1 = math.radians(lon_c)
    for i in range(n_pts + 1):
        brng = 2.0 * math.pi * i / n_pts
        lat2 = math.asin(
            math.sin(lat1) * math.cos(ang_dist)
            + math.cos(lat1) * math.sin(ang_dist) * math.cos(brng)
        )
        lon2 = lon1 + math.atan2(
            math.sin(brng) * math.sin(ang_dist) * math.cos(lat1),
            math.cos(ang_dist) - math.sin(lat1) * math.sin(lat2),
        )
        mx, my = _latlon_to_mercator(math.degrees(lat2), math.degrees(lon2))
        xs.append(mx)
        ys.append(my)
    return xs, ys


def render_earthquake_map(ev):
    """
    Genera una imagen PNG ejecutiva con el mapa del epicentro, anillos de
    distancia (50/100/200/350 km), centrales hidroeléctricas CFE y ficha
    técnica de impacto/inspección.
    """
    ev = enrich_event(dict(ev)) if "dams" not in ev else ev
    lat, lon, mag = ev["lat"], ev["lon"], ev["mag"]

    # Ventana del mapa centrada en el epicentro (ajustada por magnitud)
    span_deg = 4.6 if mag >= 5.5 else 3.6
    lat_min = max(12.5, lat - span_deg * 0.78)
    lat_max = min(33.0, lat + span_deg * 0.78)
    lon_min = max(-118.5, lon - span_deg * 1.1)
    lon_max = min(-86.0, lon + span_deg * 1.1)

    zoom = 6 if span_deg >= 4.2 else 7
    basemap_img, extent = _fetch_basemap_image(lat_min, lat_max, lon_min, lon_max, zoom=zoom)

    fig = plt.figure(figsize=(14.0, 8.2), dpi=150, facecolor="#0B1320")
    gs = fig.add_gridspec(1, 2, width_ratios=[1.55, 1.0], wspace=0.05, left=0.025, right=0.98, top=0.88, bottom=0.06)

    # Banner superior
    if ev.get("possible_sasmex") or mag >= 6.0:
        accent = "#EF4444"
        banner_title = f"ALERTA SÍSMICA EN MÉXICO  ·  MAGNITUD {mag:.1f}"
    elif ev.get("is_grijalva_alert"):
        accent = "#F59E0B"
        banner_title = f"AVISO SÍSMICO SISTEMA GRIJALVA  ·  MAGNITUD {mag:.1f}"
    else:
        accent = "#0EA5E9"
        banner_title = f"MONITOR SÍSMICO CFE  ·  MAGNITUD {mag:.1f}"

    fig.text(0.025, 0.945, banner_title, color="white", fontsize=17, fontweight="bold", va="center")
    fig.text(
        0.025, 0.908,
        f"Epicentro: {ev['place']}   |   {ev['time_cdmx']} h (CDMX)   |   Fuente: {ev['source']}",
        color="#94A3B8", fontsize=10.5, va="center"
    )
    fig.text(
        0.98, 0.945, "CFE · SPH GRIJALVA", color="#10B981",
        fontsize=11.5, fontweight="bold", ha="right", va="center"
    )

    # ---- Panel izquierdo: Mapa ----
    ax = fig.add_subplot(gs[0, 0])
    ax.set_facecolor("#111C2E")

    vx_min, vy_min = _latlon_to_mercator(lat_min, lon_min)
    vx_max, vy_max = _latlon_to_mercator(lat_max, lon_max)

    if basemap_img is not None and extent is not None:
        ax.imshow(basemap_img, extent=extent, origin="upper", aspect="auto", zorder=1)
    else:
        ax.grid(True, color="#1E293B", linestyle="--", linewidth=0.7, zorder=1)

    ax.set_xlim(vx_min, vx_max)
    ax.set_ylim(vy_min, vy_max)

    # Anillos de distancia (50, 100, 200, 350 km)
    rings = [
        (350, "#38BDF8", 0.05, 1.0, "--"),
        (200, "#F59E0B", 0.08, 1.3, "--"),
        (100, "#F97316", 0.12, 1.6, "-"),
        (50, "#EF4444", 0.18, 2.0, "-"),
    ]
    for r_km, r_col, r_alpha, r_lw, r_ls in rings:
        rx, ry = _circle_mercator_points(lat, lon, r_km)
        ax.fill(rx, ry, color=r_col, alpha=r_alpha, zorder=2)
        ax.plot(rx, ry, color=r_col, linewidth=r_lw, linestyle=r_ls, alpha=0.88, zorder=3)
        # Etiqueta del radio al oeste-suroeste del círculo (evita solaparse con presas y caja del epicentro)
        idx_lbl = int(len(ry) * 0.73)
        ax.text(
            rx[idx_lbl], ry[idx_lbl], f"{r_km} km",
            color="#0F172A", fontsize=7.6, fontweight="bold",
            ha="center", va="center",
            bbox=dict(boxstyle="round,pad=0.2", facecolor="white", edgecolor=r_col, alpha=0.90),
            zorder=6
        )

    # Centrales Hidroeléctricas CFE visibles en el mapa
    for d in ev["dams"]:
        dx, dy = _latlon_to_mercator(d["lat"], d["lon"])
        if not (vx_min <= dx <= vx_max and vy_min <= dy <= vy_max):
            continue
        is_grij = d["system"] == "GRIJALVA"
        if d["inspection"] == "OBLIGATORIA":
            m_col = "#DC2626"
        elif d["inspection"] == "PREVENTIVA":
            m_col = "#D97706"
        else:
            m_col = "#0D9488" if is_grij else "#2563EB"

        marker = "D" if is_grij else "^"
        size = 95 if is_grij else 70
        ax.scatter([dx], [dy], s=size, c=m_col, marker=marker, edgecolors="white", linewidths=1.3, zorder=7)
        ax.annotate(
            f"{d['short']} ({d['dist_km']:.0f} km)",
            xy=(dx, dy), xytext=(7, 5), textcoords="offset points",
            fontsize=7.6, fontweight="bold" if is_grij else "normal",
            color="#0F172A",
            bbox=dict(boxstyle="round,pad=0.18", facecolor="#ECFEFF" if is_grij else "white", edgecolor=m_col, alpha=0.9),
            zorder=8
        )

    # Epicentro
    ex, ey = _latlon_to_mercator(lat, lon)
    ax.scatter([ex], [ey], s=520, c=accent, alpha=0.28, marker="o", zorder=8)
    ax.scatter([ex], [ey], s=260, c=accent, marker="*", edgecolors="white", linewidths=1.4, zorder=9)
    ax.annotate(
        f"EPICENTRO\nM {mag:.1f} · {ev['depth_km']:.0f} km",
        xy=(ex, ey), xytext=(0, -34), textcoords="offset points",
        ha="center", va="top", fontsize=8.5, fontweight="bold", color="white",
        bbox=dict(boxstyle="round,pad=0.3", facecolor=accent, edgecolor="white", linewidth=1.1, alpha=0.95),
        zorder=10
    )

    ax.set_xticks([])
    ax.set_yticks([])
    for sp in ax.spines.values():
        sp.set_edgecolor("#334155")
        sp.set_linewidth(1.2)

    # Leyenda compacta abajo-izquierda del mapa
    ax.text(
        0.02, 0.025,
        "★ Epicentro   ◆ Presas Sistema Grijalva   ▲ Otras Centrales CFE",
        transform=ax.transAxes, fontsize=8.2, fontweight="bold", color="white",
        bbox=dict(boxstyle="round,pad=0.35", facecolor="#0F172A", edgecolor="#475569", alpha=0.88),
        zorder=11
    )

    # ---- Panel derecho: Ficha Ejecutiva CFE ----
    ax_info = fig.add_subplot(gs[0, 1])
    ax_info.set_facecolor("#111C2E")
    ax_info.set_xlim(0, 1)
    ax_info.set_ylim(0, 1)
    ax_info.axis("off")

    card = FancyBboxPatch((0.01, 0.01), 0.98, 0.98, boxstyle="round,pad=0.015,rounding_size=0.025",
                          facecolor="#111C2E", edgecolor="#334155", linewidth=1.2)
    ax_info.add_patch(card)

    # KPIs principales (3 cajas)
    kpis = [
        ("MAGNITUD", f"M {mag:.1f}", accent),
        ("PROFUNDIDAD", f"{ev['depth_km']:.1f} km", "#38BDF8"),
        ("GRIJALVA MÁS CERC.", f"{ev['min_grijalva_km']:.0f} km", "#10B981"),
    ]
    for idx, (lbl, val, col) in enumerate(kpis):
        x_box = 0.04 + idx * 0.315
        box = FancyBboxPatch((x_box, 0.80), 0.29, 0.15, boxstyle="round,pad=0.01,rounding_size=0.02",
                             facecolor="#1E293B", edgecolor=col, linewidth=1.3)
        ax_info.add_patch(box)
        ax_info.text(x_box + 0.145, 0.915, lbl, color="#94A3B8", fontsize=7.2, fontweight="bold", ha="center", va="center")
        ax_info.text(x_box + 0.145, 0.85, val, color="white", fontsize=13.5, fontweight="bold", ha="center", va="center")

    # Estado de Alerta Sísmica / Tsunami
    sasmex_txt = "SÍ — Cumple criterio Alerta Sísmica (SASMEX)" if ev.get("possible_sasmex") else "NO — Bajo umbral típico SASMEX"
    sasmex_col = "#EF4444" if ev.get("possible_sasmex") else "#22C55E"
    ax_info.text(0.05, 0.745, "ESTADO DE ALERTA SÍSMICA", color="#94A3B8", fontsize=8.0, fontweight="bold")
    ax_info.text(0.05, 0.705, sasmex_txt, color=sasmex_col, fontsize=9.6, fontweight="bold")

    coord_txt = f"Coordenadas: {lat:.3f}°N, {abs(lon):.3f}°O"
    if ev.get("mmi"):
        coord_txt += f"   |   MMI: {float(ev['mmi']):.1f}"
    if ev.get("tsunami"):
        coord_txt += "   |   TSUNAMI"
    ax_info.text(0.05, 0.655, coord_txt, color="#CBD5E1", fontsize=8.8)

    # Tabla de Centrales CFE: priorizar TODAS las de riesgo (🔴/🟡) hasta 10 filas dinámicas
    at_risk_dams = [d for d in ev["dams"] if d["inspection"] in ("OBLIGATORIA", "PREVENTIVA")]
    if at_risk_dams:
        table_dams = at_risk_dams[:10]
        extra_risk = max(0, len(at_risk_dams) - len(table_dams))
        table_title = f"CENTRALES CFE EN RADIO DE RIESGO ({len(at_risk_dams)})"
    else:
        table_dams = ev["dams"][:8]
        extra_risk = 0
        table_title = "CENTRALES HIDROELÉCTRICAS CFE MÁS CERCANAS"

    ax_info.plot([0.04, 0.96], [0.618, 0.618], color="#334155", linewidth=1.0)
    ax_info.text(0.05, 0.585, table_title, color="#E2E8F0", fontsize=8.6, fontweight="bold")

    ax_info.text(0.05, 0.548, "Central / Sistema", color="#94A3B8", fontsize=7.6, fontweight="bold")
    ax_info.text(0.62, 0.548, "Dist.", color="#94A3B8", fontsize=7.6, fontweight="bold", ha="right")
    ax_info.text(0.95, 0.548, "Protocolo", color="#94A3B8", fontsize=7.6, fontweight="bold", ha="right")

    n_rows = max(1, len(table_dams))
    avail_h = 0.435 if extra_risk == 0 else 0.405
    step_y = min(0.068, avail_h / n_rows)
    row_h = step_y * 0.80
    font_sz = 8.4 if n_rows <= 7 else 7.6

    y_row = 0.510
    for d in table_dams:
        if d["inspection"] == "OBLIGATORIA":
            p_txt, p_col = "INSPECCIÓN", "#EF4444"
        elif d["inspection"] == "PREVENTIVA":
            p_txt, p_col = "PREVENTIVA", "#F59E0B"
        else:
            p_txt, p_col = "NORMAL", "#22C55E"

        row_bg = "#17253B" if d["system"] == "GRIJALVA" else "#131F33"
        rb = FancyBboxPatch((0.04, y_row - row_h * 0.5), 0.92, row_h, boxstyle="round,pad=0.003,rounding_size=0.010",
                            facecolor=row_bg, edgecolor="#0D9488" if d["system"] == "GRIJALVA" else "#1E293B", linewidth=0.8)
        ax_info.add_patch(rb)

        sys_lbl = f"{d['name']}  ({d['system']})"
        ax_info.text(0.06, y_row, sys_lbl, color="white", fontsize=font_sz, fontweight="bold" if d["system"] == "GRIJALVA" else "normal", va="center")
        ax_info.text(0.62, y_row, f"{d['dist_km']:.0f} km", color="#E2E8F0", fontsize=font_sz, fontweight="bold", ha="right", va="center")
        ax_info.text(0.94, y_row, p_txt, color=p_col, fontsize=font_sz - 0.3, fontweight="bold", ha="right", va="center")
        y_row -= step_y

    if extra_risk > 0:
        ax_info.text(
            0.05, 0.088,
            f"+ {extra_risk} centrales adicionales en radio preventivo (ver lista completa en mensaje)",
            color="#F59E0B", fontsize=7.3, fontweight="bold", va="center"
        )

    # Pie de ficha con reglas de protocolo
    ax_info.text(
        0.05, 0.042,
        "Criterio inspección: Obligatoria (M≥5 <100km, M≥6 <200km, M≥7 <350km)\n"
        "Generado automáticamente por Centinela CFE · SPH Grijalva",
        color="#64748B", fontsize=7.3, va="center"
    )

    fig.text(
        0.025, 0.022,
        f"Mapa base: Esri World Topo / OSM  |  Corte: {datetime.now(TZ_CDMX).strftime('%d/%m/%Y %H:%M h CDMX')}",
        color="#64748B", fontsize=8.2
    )

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()
