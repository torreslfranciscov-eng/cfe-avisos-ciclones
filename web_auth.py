"""
Usuario y contraseña (HTTP Basic) para las páginas y herramientas web de Centinela.

Quedan abiertas solo las rutas que otros sistemas llaman sin credenciales, cada una con su
propia protección o sin información sensible:
  - /health                              comprobación de salud de Render
  - webhooks de Teams y Telegram         los llaman sus plataformas
  - /api/agent/* y /media/temp/*         el agente usa su propia clave; las imágenes, un nombre aleatorio
  - /media/cyclone/*                     imágenes públicas de avisos que Telegram y WhatsApp descargan
  - llamadas internas del servidor de WhatsApp (Node) a este mismo equipo, sin pasar por el proxy

Variables de entorno: DASHBOARD_USER y DASHBOARD_PASSWORD. Sin ellas todo lo protegido responde 503.
"""
import hmac
import logging
import os
import threading
import time

from flask import Response, request

REALM = 'Centinela SPH Grijalva'
EXENTAS = frozenset({
    "/health",
    "/api/teams/webhook",
    "/api/teams/centinela",
    "/api/telegram/webhook",
    "/api/telegram/centinela",
})
EXENTAS_PREFIJO = ("/api/agent/", "/media/temp/", "/media/cyclone/")
LOOPBACK = frozenset({"127.0.0.1", "::1"})

MAX_FALLOS = 5            # intentos fallidos permitidos por IP...
VENTANA_SEGUNDOS = 600    # ...dentro de esta ventana; después se bloquea hasta que expire
MAX_IPS = 5000

_fallos = {}              # ip -> instantes de los intentos fallidos
_lock = threading.Lock()


def es_exenta(path, remote_addr, headers):
    if path in EXENTAS or path.startswith(EXENTAS_PREFIJO):
        return True
    # Una llamada interna llega desde el mismo equipo; la que viene de internet pasa por el
    # proxy de Render, que siempre agrega X-Forwarded-For.
    return remote_addr in LOOPBACK and "X-Forwarded-For" not in headers


def _ip_cliente():
    reenviada = request.headers.get("X-Forwarded-For", "")
    return reenviada.split(",")[-1].strip() or request.remote_addr or "?"


def _bloqueada(ip, ahora):
    with _lock:
        recientes = [t for t in _fallos.get(ip, ()) if ahora - t < VENTANA_SEGUNDOS]
        if recientes:
            _fallos[ip] = recientes
        else:
            _fallos.pop(ip, None)
        return len(recientes) >= MAX_FALLOS


def _registrar_fallo(ip, ahora):
    with _lock:
        if len(_fallos) >= MAX_IPS:
            for otra in [i for i, ts in _fallos.items() if ahora - ts[-1] >= VENTANA_SEGUNDOS]:
                del _fallos[otra]
            if len(_fallos) >= MAX_IPS:
                _fallos.clear()
        _fallos.setdefault(ip, []).append(ahora)


def _pedir_credenciales():
    return Response(
        "Acceso restringido. Ingresa tu usuario y contraseña.", 401,
        {"WWW-Authenticate": f'Basic realm="{REALM}", charset="UTF-8"', "Cache-Control": "no-store"},
    )


def _revisar_acceso():
    if es_exenta(request.path, request.remote_addr, request.headers):
        return None

    usuario = os.getenv("DASHBOARD_USER", "").strip()
    clave = os.getenv("DASHBOARD_PASSWORD", "")
    if not usuario or not clave:
        logging.error("[AUTH] Falta DASHBOARD_USER o DASHBOARD_PASSWORD: se bloquea el acceso.")
        return Response("Acceso no configurado en el servidor.", 503, {"Cache-Control": "no-store"})

    ip, ahora = _ip_cliente(), time.time()
    if _bloqueada(ip, ahora):
        return Response("Demasiados intentos fallidos. Espera unos minutos.", 429,
                        {"Retry-After": str(VENTANA_SEGUNDOS), "Cache-Control": "no-store"})

    dado = request.authorization
    if dado is not None and dado.type == "basic":
        # Se comparan siempre ambos valores para no revelar cuál falló.
        usuario_ok = hmac.compare_digest((dado.username or "").encode("utf-8"), usuario.encode("utf-8"))
        clave_ok = hmac.compare_digest((dado.password or "").encode("utf-8"), clave.encode("utf-8"))
        if usuario_ok and clave_ok:
            return None
        _registrar_fallo(ip, ahora)
        logging.warning("[AUTH] Credenciales incorrectas desde %s para %s", ip, request.path)
    return _pedir_credenciales()


def proteger(app):
    app.before_request(_revisar_acceso)
