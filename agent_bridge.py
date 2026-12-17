"""
Puente entre Centinela (Render) y la PC de la intranet CFE.

La PC no es accesible desde Render, así que es ella quien pregunta (long polling):
  1. Teams pide una imagen  -> request_image() crea un trabajo y espera.
  2. GET  /api/agent/next   -> entrega el trabajo a la PC en cuanto existe.
  3. POST /api/agent/upload/<job_id> -> recibe el PNG, lo guarda en memoria y libera la espera.
  4. GET  /media/temp/<id>.png -> Teams descarga la imagen con un enlace temporal.

La cola y las imágenes viven en memoria (se pierden al reiniciar): requiere un solo proceso (gunicorn --workers 1, ver start.sh).
"""
import datetime
import hmac
import os
import threading
import time
import uuid

from flask import Blueprint, Response, jsonify, request

POLL_SECONDS = 25        # cuánto retiene Render cada consulta de la PC
WAIT_SECONDS = float(os.getenv("AGENT_WAIT_SECONDS", "7"))  # Teams corta cerca de los 10 s
CHAT_WAIT_SECONDS = 20   # WhatsApp y Telegram no tienen el límite de Teams
REUSE_SECONDS = 30       # solicitudes seguidas comparten la misma imagen
MAX_BYTES = 15 * 1024 * 1024
IMAGE_TTL_SECONDS = 24 * 3600        # vigencia del enlace
MAX_STORED_BYTES = 60 * 1024 * 1024  # al superarlo se descartan las más antiguas
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

agent_bp = Blueprint("agent_bridge", __name__)
_cond = threading.Condition()
_jobs = {}       # job_id -> trabajo
_images = {}     # id -> (bytes, vencimiento), de la más antigua a la más reciente
_latest = {}     # clave de imagen -> último resultado correcto
_poll_turn = 0   # solo la consulta más reciente de la PC puede tomar trabajos


def request_image(key, wait_seconds=None):
    """Pide una imagen a la PC. Devuelve {'path', 'data', 'modified'} o None si no respondió a tiempo."""
    deadline = time.monotonic() + (WAIT_SECONDS if wait_seconds is None else wait_seconds)
    with _cond:
        now = time.monotonic()
        recent = _latest.get(key)
        if recent and now - recent["at"] < REUSE_SECONDS:
            return recent
        for job_id in [i for i, j in _jobs.items() if j["expires"] <= now]:
            del _jobs[job_id]
        job = next((j for j in _jobs.values() if j["key"] == key and not j["done"]), None)
        if job is None:
            job = {"id": uuid.uuid4().hex, "key": key, "claimed": False, "done": False, "result": None}
            _jobs[job["id"]] = job
        job["expires"] = max(job.get("expires", 0), deadline)
        _cond.notify_all()
        while not job["done"]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            _cond.wait(remaining)
        return job["result"]


def image_stamp(image):
    """Hora de la imagen (centro de México) con aviso si lleva 10 min o más sin actualizarse."""
    age_min = int((datetime.datetime.now(datetime.timezone.utc) - image["modified"]).total_seconds() // 60)
    local_time = image["modified"].astimezone(datetime.timezone(datetime.timedelta(hours=-6)))
    stamp = f"Imagen de las {local_time:%H:%M} del {local_time:%d/%m/%Y}"
    return f"Sin actualizar desde hace {age_min} min. {stamp}" if age_min >= 10 else stamp


def _store_image(data):
    """Guarda el PNG con un nombre imposible de adivinar. Llamar con _cond tomado."""
    now = time.monotonic()
    for image_id in [i for i, (_, expires) in _images.items() if expires <= now]:
        del _images[image_id]
    while _images and sum(len(d) for d, _ in _images.values()) + len(data) > MAX_STORED_BYTES:
        del _images[next(iter(_images))]
    image_id = uuid.uuid4().hex
    _images[image_id] = (data, now + IMAGE_TTL_SECONDS)
    return f"/media/temp/{image_id}.png"


@agent_bp.before_request
def _check_token():
    if request.endpoint == "agent_bridge.temp_image":
        return None  # Teams descarga sin credenciales; protege el nombre aleatorio
    token = os.getenv("AGENT_TOKEN", "").strip()
    if not token:
        return jsonify({"error": "AGENT_TOKEN no configurado"}), 503
    received = request.headers.get("Authorization", "")
    if not hmac.compare_digest(received.encode("utf-8"), f"Bearer {token}".encode("utf-8")):
        return jsonify({"error": "No autorizado"}), 401


@agent_bp.route("/api/agent/next", methods=["GET"])
def agent_next():
    global _poll_turn
    deadline = time.monotonic() + POLL_SECONDS
    with _cond:
        _poll_turn += 1
        turn = _poll_turn
        _cond.notify_all()  # libera consultas anteriores que quedaron colgadas
        while turn == _poll_turn:
            now = time.monotonic()
            for job in _jobs.values():
                if not job["claimed"] and not job["done"] and job["expires"] > now:
                    job["claimed"] = True
                    return jsonify({"id": job["id"], "image": job["key"]})
            if now >= deadline:
                break
            _cond.wait(deadline - now)
    return "", 204


@agent_bp.route("/api/agent/upload/<job_id>", methods=["POST"])
def agent_upload(job_id):
    if (request.content_length or 0) > MAX_BYTES:
        return jsonify({"error": "Imagen demasiado grande"}), 413
    with _cond:
        job = _jobs.get(job_id)
        if not job or job["done"]:
            return jsonify({"error": "Solicitud inexistente o vencida"}), 404
    data = request.get_data()
    if not data.startswith(PNG_SIGNATURE):
        return jsonify({"error": "El archivo no es PNG"}), 400
    try:
        modified = datetime.datetime.fromtimestamp(
            int(request.headers["X-Image-Modified"]), datetime.timezone.utc)
    except (KeyError, ValueError, OverflowError, OSError):
        return jsonify({"error": "Falta X-Image-Modified válido"}), 400
    with _cond:
        job["result"] = {"path": _store_image(data), "data": data, "modified": modified, "at": time.monotonic()}
        job["done"] = True
        _latest[job["key"]] = job["result"]
        _cond.notify_all()
    return jsonify({"ok": True})


@agent_bp.route("/api/agent/power.png", methods=["GET"])
def power_image():
    """Power Monitoring para el servidor de WhatsApp (Node), que corre junto a Flask."""
    image = request_image("power", CHAT_WAIT_SECONDS)
    if not image:
        return jsonify({"error": "La PC de la intranet no respondió"}), 504
    return Response(image["data"], mimetype="image/png", headers={"X-Chart-Caption": image_stamp(image)})


@agent_bp.route("/media/temp/<image_id>.png", methods=["GET"])
def temp_image(image_id):
    with _cond:
        data, expires = _images.get(image_id, (None, 0))
    if data is None or expires <= time.monotonic():
        return "Imagen vencida", 404
    return Response(data, mimetype="image/png", headers={"Cache-Control": "private, max-age=86400"})
