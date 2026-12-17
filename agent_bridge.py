"""
Puente entre Centinela (Render) y la PC de la intranet CFE.

La PC no es accesible desde Render, así que es ella quien pregunta (long polling):
  1. Teams pide una imagen  -> request_image() crea un trabajo y espera.
  2. GET  /api/agent/next   -> entrega el trabajo a la PC en cuanto existe.
  3. POST /api/agent/upload/<job_id> -> recibe el PNG, lo sube a Azure y libera la espera.

La cola vive en memoria: requiere un solo proceso (gunicorn --workers 1, ver start.sh).
"""
import base64
import datetime
import hashlib
import hmac
import logging
import os
import threading
import time
import uuid

import requests
from flask import Blueprint, jsonify, request

import centinela_bot as bot

POLL_SECONDS = 25        # cuánto retiene Render cada consulta de la PC
WAIT_SECONDS = float(os.getenv("AGENT_WAIT_SECONDS", "7"))  # Teams corta cerca de los 10 s
REUSE_SECONDS = 30       # solicitudes seguidas comparten la misma imagen
MAX_BYTES = 15 * 1024 * 1024
TEMP_PREFIX = "temp/"    # la regla de caducidad de Azure apunta a unidades/temp/
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

agent_bp = Blueprint("agent_bridge", __name__)
_cond = threading.Condition()
_jobs = {}       # job_id -> trabajo
_latest = {}     # clave de imagen -> último resultado correcto
_poll_turn = 0   # solo la consulta más reciente de la PC puede tomar trabajos


def request_image(key, wait_seconds=None):
    """Pide una imagen a la PC. Devuelve {'url', 'modified'} o None si no respondió a tiempo."""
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


def upload_temp_png(key, data):
    """Sube el PNG a Azure con nombre único y devuelve un enlace de lectura temporal."""
    name = f"{TEMP_PREFIX}{key}-{uuid.uuid4().hex}.png"
    date = datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    version = "2020-10-02"
    path = f"/{bot.AZURE_CONTAINER}/{name}"
    to_sign = (
        f"PUT\n\n\n{len(data)}\n\nimage/png\n\n\n\n\n\n\n"
        f"x-ms-blob-type:BlockBlob\nx-ms-date:{date}\nx-ms-version:{version}\n"
        f"/{bot.AZURE_ACCOUNT}{path}"
    )
    sig = base64.b64encode(
        hmac.new(base64.b64decode(bot.AZURE_KEY), to_sign.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    r = requests.put(
        f"https://{bot.AZURE_ACCOUNT}.blob.core.windows.net{path}",
        data=data,
        headers={
            "x-ms-blob-type": "BlockBlob",
            "x-ms-date": date,
            "x-ms-version": version,
            "Content-Type": "image/png",
            "Authorization": f"SharedKey {bot.AZURE_ACCOUNT}:{sig}",
        },
        timeout=15,
    )
    r.raise_for_status()
    url = bot.generate_blob_sas_url(bot.AZURE_CONTAINER, name)
    if not url:
        raise RuntimeError("No se pudo firmar el enlace temporal")
    return url


@agent_bp.before_request
def _check_token():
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
    try:
        url = upload_temp_png(job["key"], data)
    except Exception as e:
        logging.error(f"[AGENTE] Error al subir a Azure: {e}")
        return jsonify({"error": "No se pudo subir a Azure"}), 502
    with _cond:
        job["result"] = {"url": url, "modified": modified, "at": time.monotonic()}
        job["done"] = True
        _latest[job["key"]] = job["result"]
        _cond.notify_all()
    return jsonify({"ok": True})
