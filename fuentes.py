"""
Capa de fuentes de precios.

Existe para que ninguna caída de un origen tumbe la app. El 09/09/2026 el SEPA
se cayó (verificado: ICMP responde, TCP :443 no, desde Argentina, Render y Azure)
y la app quedó inutilizable porque el SEPA era el único origen posible.

Contrato central — `Fuente.buscar()` NUNCA levanta excepción por una cadena caída.
Devuelve `Resultado`, que separa lo que se pudo traer de lo que falló. Quien llama
decide qué hacer con un resultado parcial; lo que no puede pasar es que Carrefour
timeouteando deje al usuario sin los precios de Día.

No agrega dependencias: usa `requests`, que ya está en requirements.txt.
"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Protocol

import threading
from http.cookiejar import DefaultCookiePolicy

import requests
from requests.adapters import HTTPAdapter

log = logging.getLogger(__name__)


# 26/12: conexiones reutilizadas. Antes cada consulta a un súper abría una conexión nueva
# (TCP + TLS) con `requests.get`; desde Render hasta los servidores de las cadenas eso son
# varios viajes de ida y vuelta y CPU que el plan free casi no tiene. Con una sesión
# compartida, la segunda búsqueda al mismo súper (la siguiente letra que se tipea) reusa
# la conexión abierta. Las cookies no se guardan: VTEX manda cookies de segmento y no
# queremos que una consulta cambie los precios de la siguiente.
_GET_ORIGINAL = requests.get
_sesion_http = None
_lock_sesion = threading.Lock()


def _sesion() -> requests.Session:
    global _sesion_http
    if _sesion_http is None:
        with _lock_sesion:
            if _sesion_http is None:
                s = requests.Session()
                s.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
                adaptador = HTTPAdapter(pool_connections=20, pool_maxsize=16, max_retries=0)
                s.mount("https://", adaptador)
                s.mount("http://", adaptador)
                _sesion_http = s
    return _sesion_http


def _get(url, **kwargs):
    """`requests.get` con la sesión compartida. Si un test reemplazó `requests.get`, se usa el reemplazo."""
    if requests.get is not _GET_ORIGINAL:
        return requests.get(url, **kwargs)
    return _sesion().get(url, **kwargs)


# ─────────────────────────────────────────────────────────────────
#  MODELO
# ─────────────────────────────────────────────────────────────────

@dataclass
class Oferta:
    """Un precio de un producto en una cadena, normalizado."""
    cadena: str
    producto: str
    precio: float
    precio_lista: Optional[float] = None   # si difiere de `precio`, hay oferta
    ean: Optional[str] = None              # matching por código de barras
    marca: Optional[str] = None
    promos: list[str] = field(default_factory=list)   # Teasers de VTEX → roadmap 4.1
    disponible: bool = True
    origen: str = ""                       # "vtex", "coto", "sepa", "manual"
    # Qué cubre `precio`: `contenido` × `unidad_medida`, declarado por la propia
    # fuente, sin parsear el nombre.
    # ✏️ Hasta la Tarea 25 (14/09) este comentario decía que `Price` era el precio
    # del artículo y `unitMultiplier` su contenido ("verificado el 11/09: las cuotas
    # dan el mismo total"). Era falso. MEDIDO contra el carrito de VTEX (la simulación
    # de checkout reproduce el de Santiago: pollo de Día, $13.170): `Price` cotiza UNA
    # unidad de medida —el kilo— y `unitMultiplier` es el PASO DE VENTA, lo que agrega
    # un click (Vea vende el "Pollo Entero 2 Kg" de a 0,5 kg), no el paquete. El
    # carrito cobra FullSellingPrice = Price × unitMultiplier en 284 de 284 filas.
    # Un pesable queda como precio del kilo con contenido 1 (decisión de Santiago: la
    # cantidad de la canasta de un pesable son kilos); una "un" con multiplicador,
    # como lo que cobra el click, con contenido = multiplicador.
    unidad_medida: Optional[str] = None     # "kg", "un", "g", "lt"…
    contenido: Optional[float] = None       # cuántas `unidad_medida` cubre `precio`
    imagen: Optional[str] = None           # 22/12: foto del producto, solo para mostrar
    ts: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    @property
    def tiene_oferta(self) -> bool:
        return (self.precio_lista is not None
                and self.precio_lista > 0
                and self.precio < self.precio_lista)

    @property
    def descuento_pct(self) -> Optional[float]:
        if not self.tiene_oferta:
            return None
        return round((1 - self.precio / self.precio_lista) * 100, 1)


@dataclass
class Resultado:
    """
    Lo que se pudo traer + lo que falló. Nunca una excepción.

    `parcial` es lo que el frontend necesita para avisarle al usuario que está
    viendo una comparación incompleta, en vez de mostrarle un óptimo mentiroso
    calculado sobre la mitad de las cadenas.

    `vacias` son las cadenas que contestaron bien (200) y sin ninguna oferta: hoy,
    solo Coto (Tarea 22, Abierto 2). Va APARTE de `fallidas` a propósito: no cambia
    `parcial`, `cobertura_pct` ni `aviso`, ni lo que llega a /api/comparar. Es una
    alarma, no una decisión — si un vacío cuenta como caída lo van a decir la línea
    `[coto-vacio]` del log y la sonda.
    """
    ofertas: list[Oferta] = field(default_factory=list)
    fallidas: dict[str, str] = field(default_factory=dict)   # cadena -> motivo
    consultadas: list[str] = field(default_factory=list)
    vacias: dict[str, str] = field(default_factory=dict)     # cadena -> detalle

    @property
    def parcial(self) -> bool:
        return bool(self.fallidas)

    @property
    def cobertura_pct(self) -> float:
        if not self.consultadas:
            return 0.0
        ok = len(self.consultadas) - len(self.fallidas)
        return round(ok / len(self.consultadas) * 100, 1)

    @property
    def aviso(self) -> Optional[str]:
        if not self.parcial:
            return None
        nombres = ", ".join(sorted(self.fallidas))
        return f"Sin datos de {nombres}. La comparación puede estar incompleta."


class Fuente(Protocol):
    """Interfaz que toda fuente de precios tiene que cumplir."""

    nombre: str

    def cadenas_soportadas(self) -> list[str]: ...

    def buscar(self, query: str, cadenas: Optional[list[str]] = None) -> Resultado: ...


# ─────────────────────────────────────────────────────────────────
#  VTEX
# ─────────────────────────────────────────────────────────────────

# Verificado el 09/09/2026: las 6 responden JSON sin token en
# /api/catalog_system/pub/products/search/
VTEX_BASES = {
    "Carrefour":  "https://www.carrefour.com.ar",
    "Jumbo":      "https://www.jumbo.com.ar",
    "Disco":      "https://www.disco.com.ar",
    "Vea":        "https://www.vea.com.ar",
    "Día":        "https://diaonline.supermercadosdia.com.ar",
    "Chango Más": "https://www.masonline.com.ar",
}

# MEDIDO el 09/09/2026 contra Carrefour: la ventana `_to - _from` no puede pasar de 50
# ("Parameter _to can't be greater than 50") y `_from` no puede pasar de 2500. O sea:
# 50 productos por request, 2500 por consulta como máximo.
VTEX_PAGINA = 50
VTEX_VENTANA_MAX = 50
VTEX_FROM_MAX = 2500

# Un "descuento" por encima de esto no es un descuento: es un ListPrice en otra escala.
# MEDIDO: Vea publica ListPrice ≈ Price × 82,6 en el 100% de su catálogo, lo que daba
# 98,8% OFF en todos sus productos. Los descuentos reales observados no pasan del 49%.
DESCUENTO_MAX_PCT = 90.0

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")


def _bf(dic: dict, clave: str):
    """
    Lee un campo de VTEX tolerando la serialización .NET.

    El endpoint `catalog_system/pub` devuelve los Teasers con los nombres de campo
    internos de C#: `<Name>k__BackingField` en vez de `name`. MEDIDO el 09/09/2026:
    leyendo `name` salían 0 promos de 4 cadenas; con la clave real, 92.
    Se prueban las dos formas porque otros endpoints de VTEX sí devuelven camelCase.
    """
    if not isinstance(dic, dict):
        return None
    for k in (clave, clave[0].lower() + clave[1:], f"<{clave}>k__BackingField"):
        if k in dic:
            return dic[k]
    return None


def _primera_imagen(item: dict) -> Optional[str]:
    """22/12: la URL de la primera foto del SKU (`items[0].images[0].imageUrl`), o None."""
    try:
        url = ((item.get("images") or [])[0] or {}).get("imageUrl")
    except (IndexError, AttributeError, TypeError):
        return None
    return url if isinstance(url, str) and url.startswith("https://") else None


def _nombres_teasers(teasers) -> list[str]:
    vistos: list[str] = []
    for t in (teasers or []):
        n = _bf(t, "Name")
        if n and n not in vistos:
            vistos.append(str(n))
    return vistos


# `measurementUnit` que no dicen contenido: son "una unidad", que es lo mismo que no
# declarar nada. Vive acá y no en precios_vtex.py porque `_a_oferta` la necesita para
# decidir qué cotiza el precio, y precios_vtex importa de este módulo.
_UNIDAD_SIN_CONTENIDO = {"un", "unidad", "unidades", "u"}


def _precio_lista(oferta: dict, precio: float, multiplicador: float = 1.0) -> Optional[float]:
    """
    El precio tachado, o None si no hay oferta real. En la escala de `Price`.

    No alcanza con `ListPrice or PriceWithoutDiscount`: en Vea el ListPrice está en
    otra escala y daba 98,8% de descuento en todo el catálogo; en Carrefour, en cambio,
    el ListPrice SÍ es el precio tachado correcto y el PriceWithoutDiscount es menor.
    Por eso se toma el mayor de los candidatos que produzca un descuento creíble.

    `FullSellingPrice` es Price × unitMultiplier —lo que cobra un click—, así que se
    divide por el multiplicador antes de compararlo. MEDIDO (Tarea 25): sin dividir, el
    pollo `kg`/3.0 daba 66,7% OFF y las medialunas `un`/6 83,3%; 30 descuentos falsos en
    las tres capturas.
    """
    candidatos = []
    for campo in ("ListPrice", "PriceWithoutDiscount", "FullSellingPrice"):
        v = oferta.get(campo)
        try:
            v = float(v) if v else 0.0
        except (TypeError, ValueError):
            continue
        if campo == "FullSellingPrice" and multiplicador:
            v /= multiplicador
        if v > precio and (1 - precio / v) * 100 <= DESCUENTO_MAX_PCT:
            candidatos.append(v)
    return max(candidatos) if candidatos else None


class FuenteVTEX:
    """
    Adaptador de las tiendas online sobre VTEX.

    Da lo que el SEPA no da: el precio con la oferta web ya aplicada, y las
    promos bancarias con BIN de tarjeta en `Teasers`.
    No da lo que el SEPA sí daba: precio por sucursal física. Por eso el filtro
    geográfico se resuelve aparte, contra el catálogo estático de sucursales.
    """

    nombre = "vtex"

    def __init__(self, timeout: tuple[int, int] = (8, 15), max_reintentos: int = 2,
                 pagina: int = VTEX_PAGINA, bases: Optional[dict[str, str]] = None):
        self.timeout = timeout
        self.max_reintentos = max_reintentos
        self.pagina = pagina
        self.bases = bases if bases is not None else VTEX_BASES

    def cadenas_soportadas(self) -> list[str]:
        return sorted(self.bases)

    # ── HTTP ──────────────────────────────────────────────────────
    def _pedir(self, cadena: str, query: str, filtro: Optional[str] = None) -> list[dict]:
        """`query` es texto libre (ft=); con `filtro` se pide por filtro exacto (fq=), ej. un EAN."""
        base = self.bases[cadena]
        if filtro:
            url = (f"{base}/api/catalog_system/pub/products/search/"
                   f"?fq={requests.utils.quote(filtro)}&_from=0&_to={self.pagina - 1}")
        else:
            url = (f"{base}/api/catalog_system/pub/products/search/"
                   f"?ft={requests.utils.quote(query)}&_from=0&_to={self.pagina - 1}")

        ultimo = None
        for intento in range(1, self.max_reintentos + 1):
            try:
                r = _get(
                    url,
                    headers={"User-Agent": UA, "Accept": "application/json"},
                    timeout=self.timeout,
                )
                # 429: el server nos está pidiendo que bajemos el ritmo. Se respeta.
                if r.status_code == 429:
                    espera = int(r.headers.get("Retry-After", 2 ** intento))
                    log.warning("[vtex:%s] 429, esperando %ss", cadena, espera)
                    ultimo = RuntimeError(f"rate limited (429), retry-after={espera}")
                    if intento < self.max_reintentos:
                        time.sleep(min(espera, 10))
                    continue
                r.raise_for_status()
                data = r.json()
                if not isinstance(data, list):
                    raise ValueError(f"esperaba lista, vino {type(data).__name__}")
                return data
            except Exception as e:                    # noqa: BLE001 — se reporta, no se propaga
                ultimo = e
                if intento < self.max_reintentos:
                    time.sleep(0.5 * 2 ** (intento - 1))
        raise ultimo if ultimo else RuntimeError("fallo desconocido")

    # ── Parseo ────────────────────────────────────────────────────
    @staticmethod
    def _a_oferta(cadena: str, prod: dict) -> Optional[Oferta]:
        """
        Un producto VTEX -> Oferta. Devuelve None si le falta lo indispensable.
        Tolerante a propósito: la forma real varía entre cadenas y un KeyError
        acá tiraría abajo la cadena entera.
        """
        try:
            item = (prod.get("items") or [])[0]
            oferta = ((item.get("sellers") or [])[0]).get("commertialOffer") or {}
        except (IndexError, TypeError, AttributeError):
            return None

        precio = oferta.get("Price")
        if precio in (None, 0):
            return None

        price = float(precio)
        unidad = (item.get("measurementUnit") or "").strip().lower()
        try:
            multiplicador = float(item.get("unitMultiplier"))
        except (TypeError, ValueError):
            multiplicador = None

        # Qué cotiza `precio` (Tarea 25, ver `Oferta`):
        #  - unidad con contenido (kg, g, lt…): `Price`, el precio de UNA unidad de medida.
        #    El paso de venta no entra: "2 kg de pollo" son 2 × el kilo en las 5 cadenas.
        #  - "un" con multiplicador ≠ 1: un click son `multiplicador` unidades y el carrito
        #    cobra FullSellingPrice ("Medialunas 6u": $609 la unidad, $3.654 el click). El
        #    contenido sale del título, que describe lo que se compra.
        #  - "un" / 1.0, la inmensa mayoría: Price == FullSellingPrice, no cambia nada.
        escala = 1.0
        if unidad and unidad not in _UNIDAD_SIN_CONTENIDO:
            precio, contenido = price, 1.0
        elif multiplicador and multiplicador != 1.0:
            escala = multiplicador
            try:
                precio = float(oferta.get("FullSellingPrice") or 0) or round(price * multiplicador, 2)
            except (TypeError, ValueError):
                precio = round(price * multiplicador, 2)
            contenido = multiplicador
        else:
            precio, contenido = price, multiplicador

        lista = _precio_lista(oferta, price, multiplicador or 1.0)
        if lista is not None:
            lista = round(lista * escala, 2)
        teasers = _nombres_teasers(oferta.get("Teasers"))

        return Oferta(
            cadena=cadena,
            producto=prod.get("productName") or "",
            precio=precio,
            precio_lista=lista,
            ean=item.get("ean") or None,
            marca=prod.get("brand") or None,
            promos=teasers,
            disponible=bool(oferta.get("IsAvailable", True))
                       and (oferta.get("AvailableQuantity") or 0) > 0,
            origen="vtex",
            unidad_medida=(item.get("measurementUnit") or None),
            contenido=contenido,
            imagen=_primera_imagen(item),
        )

    # ── API pública ───────────────────────────────────────────────
    def buscar(self, query: str, cadenas: Optional[list[str]] = None) -> Resultado:
        objetivo = [c for c in (cadenas or self.cadenas_soportadas()) if c in self.bases]
        res = Resultado(consultadas=objetivo)
        if not objetivo:
            return res

        # En paralelo: son 7 cadenas independientes. En serie, con el timeout de
        # 8+15s, una sola cadena lenta arrastraría a todas.
        with ThreadPoolExecutor(max_workers=min(len(objetivo), 8)) as pool:
            futuros = {pool.submit(self._pedir, c, query): c for c in objetivo}
            for fut in as_completed(futuros):
                cadena = futuros[fut]
                try:
                    productos = fut.result()
                except Exception as e:                # noqa: BLE001 — este es el punto
                    res.fallidas[cadena] = f"{type(e).__name__}: {str(e)[:120]}"
                    log.warning("[vtex:%s] falló: %s", cadena, e)
                    continue
                for p in productos:
                    of = self._a_oferta(cadena, p)
                    if of:
                        res.ofertas.append(of)

        log.info("[vtex] '%s': %d ofertas de %d/%d cadenas",
                 query, len(res.ofertas),
                 len(objetivo) - len(res.fallidas), len(objetivo))
        return res

    def buscar_ean(self, ean: str, cadenas: Optional[list[str]] = None) -> Resultado:
        """
        22/12 (escáner): el producto con ese código de barras en cada cadena VTEX.
        VTEX lo busca por filtro exacto (`fq=alternateIds_Ean:`), no por texto.
        """
        objetivo = [c for c in (cadenas or self.cadenas_soportadas()) if c in self.bases]
        res = Resultado(consultadas=objetivo)
        with ThreadPoolExecutor(max_workers=max(1, min(len(objetivo), 8))) as pool:
            futuros = {pool.submit(self._pedir, c, "", f"alternateIds_Ean:{ean}"): c
                       for c in objetivo}
            for fut in as_completed(futuros):
                cadena = futuros[fut]
                try:
                    productos = fut.result()
                except Exception as e:                # noqa: BLE001
                    res.fallidas[cadena] = f"{type(e).__name__}: {str(e)[:120]}"
                    continue
                for p in productos:
                    of = self._a_oferta(cadena, p)
                    if of:
                        res.ofertas.append(of)
        return res


# ─────────────────────────────────────────────────────────────────
#  COTO — no es VTEX (Oracle/Endeca), formato propio
# ─────────────────────────────────────────────────────────────────

def _o_signo(v):
    """Un número para el log, o "?" si no se sabe: la convención de `tests/sonda_coto.py`."""
    return "?" if v is None else v


class FuenteCoto:
    """
    Coto no corre VTEX. Endpoint verificado el 09/09/2026:
        https://www.coto.com.ar/sitios/cdigi/categoria?Ntt={q}&format=json
    (cotodigital.com.ar redirige 302 a coto.com.ar — hay que seguir el redirect.)
    """

    nombre = "coto"
    BASE = "https://www.coto.com.ar/sitios/cdigi/categoria"

    def __init__(self, timeout: tuple[int, int] = (8, 15)):
        self.timeout = timeout

    def cadenas_soportadas(self) -> list[str]:
        return ["Coto"]

    def buscar(self, query: str, cadenas: Optional[list[str]] = None) -> Resultado:
        res = Resultado(consultadas=["Coto"])
        if cadenas and "Coto" not in cadenas:
            res.consultadas = []
            return res
        try:
            t0 = time.monotonic()
            r = _get(
                self.BASE,
                params={"Ntt": query, "format": "json"},
                headers={"User-Agent": UA, "Accept": "application/json"},
                timeout=self.timeout,
                allow_redirects=True,
            )
            ms = round((time.monotonic() - t0) * 1000)
            r.raise_for_status()
            data = r.json()
            for of in self._parsear(data):
                res.ofertas.append(of)
            if not res.ofertas:
                res.vacias["Coto"] = self._avisar_vacio(query, r, data, len(res.ofertas), ms)
        except Exception as e:                        # noqa: BLE001
            res.fallidas["Coto"] = f"{type(e).__name__}: {str(e)[:120]}"
            log.warning("[coto] falló: %s", e)
        return res

    # Ruta real, VERIFICADA el 09/09/2026 contra la respuesta del sitio:
    #   contents[].Main[].contents[].records[].records[0].attributes
    # Los atributos llevan prefijo (`product.` / `sku.`) y CADA VALOR ES UN ARRAY DE UNO.
    # La versión anterior buscaba "activePrice"/"description" sin prefijo y con valores
    # escalares: contra la respuesta real capturaba CERO productos, y como no levantaba
    # excepción, Coto desaparecía de la comparación sin que nada lo avisara.

    @staticmethod
    def _uno(attrs: dict, clave: str):
        v = attrs.get(clave)
        if isinstance(v, list):
            return v[0] if v else None
        return v

    @staticmethod
    def _hallar_records(data) -> list:
        """El primer nodo con `records` cuyos elementos son a su vez agregados."""
        encontrado: list = []

        def recorrer(nodo):
            if encontrado:
                return
            if isinstance(nodo, dict):
                recs = nodo.get("records")
                if isinstance(recs, list) and recs and isinstance(recs[0], dict) \
                        and isinstance(recs[0].get("records"), list):
                    encontrado.extend(recs)
                    return
                for v in nodo.values():
                    recorrer(v)
            elif isinstance(nodo, list):
                for v in nodo:
                    recorrer(v)

        recorrer(data)
        return encontrado

    @staticmethod
    def _total_endeca(data) -> Optional[int]:
        """
        `totalNumRecs`: el total que declara Endeca, no la página de 24. None si no está.

        Copia de `total_endeca` de `tests/sonda_coto.py` (:131-149), porque producción no importa
        de `tests/`. `test_coto_vacio.py` la corre sobre los bodies que guardó la sonda, contra el
        total que la sonda registró con la suya.
        """
        encontrado = []

        def recorrer(nodo):
            if encontrado:
                return
            if isinstance(nodo, dict):
                if isinstance(nodo.get("totalNumRecs"), int):
                    encontrado.append(nodo["totalNumRecs"])
                    return
                for v in nodo.values():
                    recorrer(v)
            elif isinstance(nodo, list):
                for v in nodo:
                    recorrer(v)

        recorrer(data)
        return encontrado[0] if encontrado else None

    def _avisar_vacio(self, query: str, r, data, ofertas: int, ms: int) -> str:
        """
        Coto contestó 200 y no salió ninguna oferta (Tarea 22, Abierto 2). Deja UNA línea WARNING y
        devuelve el detalle que va a `vacias`.

        La línea es para separar, mirando el log, los dos vacíos que hoy se ven iguales. MEDIDO el
        24/09: el anómalo es `contents: []` sin `totalNumRecs` (total=?, ~1,5 KB, 63–78 ms); el
        legítimo, `records: []` con `totalNumRecs: 0` (total=0, ~173 KB, ~150 ms). `records` es lo que
        encuentra `_hallar_records`, contado solo acá: 0 es "no vino nada", y más de 0 con 0 ofertas
        es "vino y `_parsear` lo descartó entero", la forma del bug del 09/09.
        """
        records = len(self._hallar_records(data))
        total = self._total_endeca(data)
        log.warning("[coto-vacio] q=%s status=%s bytes=%s records=%s ofertas=%s total=%s ms=%s",
                    query, r.status_code, len(r.content), _o_signo(records), ofertas,
                    _o_signo(total), ms)
        return f"HTTP {r.status_code} sin ofertas (records={_o_signo(records)}, total={_o_signo(total)})"

    @classmethod
    def _parsear(cls, data) -> list[Oferta]:
        out: list[Oferta] = []
        for rec in cls._hallar_records(data):
            hijos = rec.get("records") or []
            attrs = (hijos[0] if hijos else {}).get("attributes") or {}
            nombre = cls._uno(attrs, "product.description") or cls._uno(attrs, "sku.displayName")
            crudo = cls._uno(attrs, "sku.activePrice")
            if not nombre or crudo in (None, ""):
                continue
            try:
                precio = float(crudo)
            except (TypeError, ValueError):
                continue
            if precio <= 0:
                continue
            # OJO: `sku.referencePrice` NO es el precio tachado, es el precio por unidad
            # de medida (papel higiénico: activePrice 7396,99 · referencePrice 184,93 el m²).
            # Usarlo como precio_lista repetiría el bug de Vea. Las promos vienen aparte.
            #
            # Pesables: `activePrice` es el precio del KILO. MEDIDO (Tarea 25, 14/09): 57
            # pesables, todos descUnidad=KGS; activePrice == referencePrice en los 35 que
            # traen referencia. Misma regla que VTEX: contenido 1 kg. El paso de venta
            # (`saltoCantidad`) no se usa: está en 18 de 57 y nadie vio el carrito de Coto.
            por_kilo = (str(cls._uno(attrs, "product.unidades.esPesable") or "") == "1"
                        and str(cls._uno(attrs, "product.unidades.descUnidad") or "").strip().upper() == "KGS")
            out.append(Oferta(
                cadena="Coto",
                producto=str(nombre).strip(),
                precio=precio,
                precio_lista=None,
                ean=cls._uno(attrs, "product.eanPrincipal"),
                marca=cls._uno(attrs, "product.brand"),
                promos=cls._promos(attrs),
                origen="coto",
                unidad_medida="kg" if por_kilo else None,
                contenido=1.0 if por_kilo else None,
                imagen=cls._uno(attrs, "product.mediumImage.url") or None,
            ))
        return out

    @classmethod
    def _promos(cls, attrs: dict) -> list[str]:
        """`product.dtoDescuentos` es un string con JSON adentro."""
        salida: list[str] = []
        for campo in ("product.dtoDescuentos", "product.dtoDescuentosMediosPago"):
            crudo = cls._uno(attrs, campo)
            if not crudo or crudo == "[]":
                continue
            try:
                items = json.loads(crudo) if isinstance(crudo, str) else crudo
            except (ValueError, TypeError):
                continue
            for d in (items or []):
                if not isinstance(d, dict):
                    continue
                texto = " ".join(str(d.get(k, "")).strip() for k in
                                 ("textoDescuento", "textoLlevando") if d.get(k)).strip()
                if texto and texto not in salida:
                    salida.append(texto)
        return salida


# ─────────────────────────────────────────────────────────────────
#  COMPOSICIÓN
# ─────────────────────────────────────────────────────────────────

class FuenteCompuesta:
    """
    Varias fuentes como una sola. Si una se cae, las demás siguen respondiendo:
    es el punto de todo este módulo.
    """

    nombre = "compuesta"

    def __init__(self, *fuentes: Fuente):
        self.fuentes = list(fuentes)

    def cadenas_soportadas(self) -> list[str]:
        vistas: list[str] = []
        for f in self.fuentes:
            for c in f.cadenas_soportadas():
                if c not in vistas:
                    vistas.append(c)
        return sorted(vistas)

    def buscar(self, query: str, cadenas: Optional[list[str]] = None) -> Resultado:
        total = Resultado()
        for f in self.fuentes:
            try:
                r = f.buscar(query, cadenas)
            except Exception as e:                    # noqa: BLE001 — cinturón y tiradores
                log.error("[compuesta] la fuente %s levantó excepción: %s", f.nombre, e)
                continue
            total.ofertas.extend(r.ofertas)
            total.fallidas.update(r.fallidas)
            total.vacias.update(r.vacias)
            for c in r.consultadas:
                if c not in total.consultadas:
                    total.consultadas.append(c)
        return total


def fuente_por_defecto() -> FuenteCompuesta:
    return FuenteCompuesta(FuenteVTEX(), FuenteCoto())
