"""
22/12: topes para las rutas abiertas que salen a consultar las tiendas.

Sin estos topes, cualquiera podía mandar a /api/comparar una lista de cientos de
productos con un radio enorme, muchas veces por minuto. Cada producto consulta 6 a 8
tiendas, así que eso podía tumbar Render free o hacer que las cadenas bloqueen la IP
de Render para todos (ver docs/DECISIONES.md, sección 4).

Todo vive en memoria del proceso: alcanza para un solo servidor y no suma
dependencias (RAM de Render free). Si Render reinicia, los contadores arrancan de cero.
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Optional

from fastapi import HTTPException, Request

# ── Topes de la comparación ──
MAX_PRODUCTOS = int(os.environ.get("MAX_PRODUCTOS", "50"))
MAX_RADIO_KM = float(os.environ.get("MAX_RADIO_KM", "20"))   # el máximo de la barra de la app
MIN_RADIO_KM = 0.5
MAX_LARGO_TEXTO = 200   # nombre o marca de un producto


def ip_cliente(request: Request) -> str:
    """
    IP de quien llama. Render pasa la IP real en X-Forwarded-For (la primera).

    Ese header lo puede inventar el que llama, así que este límite frena el abuso
    común, no a alguien decidido: para eso está además el límite global.
    """
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        primera = xff.split(",")[0].strip()
        if primera:
            return primera
    return request.client.host if request.client else "desconocida"


class LimitePorMinuto:
    """Ventana deslizante de 60 s: `por_ip` pedidos por IP y `global_` entre todos."""

    def __init__(self, nombre: str, por_ip: int, global_: int, ventana_s: float = 60.0):
        self.nombre = nombre
        self.por_ip = por_ip
        self.global_ = global_
        self.ventana_s = ventana_s
        self._por_ip: dict[str, deque] = {}
        self._todos: deque = deque()
        self._lock = threading.Lock()

    def _limpiar(self, cola: deque, ahora: float) -> None:
        while cola and ahora - cola[0] >= self.ventana_s:
            cola.popleft()

    def registrar(self, ip: str, ahora: Optional[float] = None) -> None:
        ahora = time.monotonic() if ahora is None else ahora
        with self._lock:
            self._limpiar(self._todos, ahora)
            if len(self._todos) >= self.global_:
                raise HTTPException(
                    503, "Hay mucha gente usando la app en este momento. Probá en un minuto.",
                    headers={"Retry-After": "30"})
            cola = self._por_ip.setdefault(ip, deque())
            self._limpiar(cola, ahora)
            if len(cola) >= self.por_ip:
                raise HTTPException(
                    429, "Hiciste muchas consultas seguidas. Esperá un minuto y probá de nuevo.",
                    headers={"Retry-After": "60"})
            cola.append(ahora)
            self._todos.append(ahora)
            # Que el diccionario no crezca sin fin con IPs que ya no vuelven.
            if len(self._por_ip) > 5000:
                for k in [k for k, c in self._por_ip.items() if not c or ahora - c[-1] >= self.ventana_s]:
                    del self._por_ip[k]

    def reiniciar(self) -> None:
        with self._lock:
            self._por_ip.clear()
            self._todos.clear()


LIMITE_COMPARAR = LimitePorMinuto(
    "comparar",
    por_ip=int(os.environ.get("LIMITE_COMPARAR_IP", "20")),
    global_=int(os.environ.get("LIMITE_COMPARAR_GLOBAL", "300")))
# El alta pregunta mientras el usuario escribe (200 ms de espera y un reintento).
LIMITE_SUGERENCIAS = LimitePorMinuto(
    "sugerencias",
    por_ip=int(os.environ.get("LIMITE_SUGERENCIAS_IP", "120")),
    global_=int(os.environ.get("LIMITE_SUGERENCIAS_GLOBAL", "1500")))
LIMITE_EAN = LimitePorMinuto(
    "ean",
    por_ip=int(os.environ.get("LIMITE_EAN_IP", "30")),
    global_=int(os.environ.get("LIMITE_EAN_GLOBAL", "400")))


def limite_comparar(request: Request) -> None:
    LIMITE_COMPARAR.registrar(ip_cliente(request))


def limite_sugerencias(request: Request) -> None:
    LIMITE_SUGERENCIAS.registrar(ip_cliente(request))


def limite_ean(request: Request) -> None:
    LIMITE_EAN.registrar(ip_cliente(request))


def acotar_radio(radio_km: float) -> float:
    try:
        r = float(radio_km)
    except (TypeError, ValueError):
        return MIN_RADIO_KM
    if r != r:   # NaN
        return MIN_RADIO_KM
    return max(MIN_RADIO_KM, min(r, MAX_RADIO_KM))


def validar_canasta(canasta: list) -> None:
    if len(canasta) > MAX_PRODUCTOS:
        raise HTTPException(
            400, f"La lista puede tener hasta {MAX_PRODUCTOS} productos. Tiene {len(canasta)}.")
    for p in canasta:
        for campo in ("nombre", "marca", "cantidad_texto"):
            if len(getattr(p, campo, "") or "") > MAX_LARGO_TEXTO:
                raise HTTPException(400, f"Un producto tiene el {campo} demasiado largo.")
        if len(getattr(p, "palabras_clave", []) or []) > 20 or len(getattr(p, "marcas_aceptadas", []) or []) > 20:
            raise HTTPException(400, "Un producto tiene demasiadas marcas o palabras clave.")


# ── Caché corto de búsquedas en las tiendas ──
CACHE_BUSQUEDAS_TTL_S = float(os.environ.get("CACHE_BUSQUEDAS_TTL_S", str(10 * 60)))
CACHE_BUSQUEDAS_MAX = 500


class FuenteConCache:
    """
    Envuelve una fuente y guarda 10 minutos cada búsqueda (texto + cadenas).
    Dos listas con "leche" en la misma zona consultan las tiendas una sola vez.
    Un resultado con alguna cadena caída no se guarda, para reintentar la próxima.
    """

    def __init__(self, fuente, ttl_s: float = CACHE_BUSQUEDAS_TTL_S, maximo: int = CACHE_BUSQUEDAS_MAX):
        self._fuente = fuente
        self.nombre = getattr(fuente, "nombre", "cache")
        self.ttl_s = ttl_s
        self.maximo = maximo
        self._guardado: dict[tuple, tuple[float, object]] = {}
        self._lock = threading.Lock()

    def cadenas_soportadas(self) -> list[str]:
        return self._fuente.cadenas_soportadas()

    def __getattr__(self, nombre):   # lo demás (p. ej. buscar_ean) pasa directo
        return getattr(self._fuente, nombre)

    def buscar(self, query: str, cadenas: Optional[list[str]] = None):
        clave = (" ".join(query.lower().split()), tuple(sorted(cadenas)) if cadenas else None)
        ahora = time.monotonic()
        with self._lock:
            guardado = self._guardado.get(clave)
            if guardado and ahora - guardado[0] < self.ttl_s:
                return guardado[1]
        r = self._fuente.buscar(query, cadenas)
        if not getattr(r, "fallidas", None):
            with self._lock:
                if len(self._guardado) >= self.maximo:
                    viejos = sorted(self._guardado.items(), key=lambda kv: kv[1][0])
                    for k, _ in viejos[: len(viejos) // 2]:
                        del self._guardado[k]
                self._guardado[clave] = (ahora, r)
        return r
