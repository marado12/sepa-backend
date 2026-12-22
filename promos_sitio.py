"""
Promos bancarias tomadas de las tiendas online (roadmap 4.1).

Hoy las promos viven hardcodeadas en `PROMOS_DEFAULT` (main.py) y en
`BancosScreen.jsx`. El roadmap las marca como "la deuda más urgente de este
bloque: promos vencidas = recomendaciones equivocadas".

Los `Teasers` de VTEX traen la promo vigente por producto y por cadena, con los
BIN de tarjeta. Vienen en la MISMA respuesta que el precio, así que no cuesta
una request extra.

REGLA DE PRECEDENCIA (decisión de Santiago): la promo automatizada del sitio
siempre le gana a la cargada a mano. Si el sitio dice algo sobre una cadena, eso
manda para esa cadena. Las manuales quedan como fallback de las cadenas de las
que el sitio no dijo nada.

── La trampa importante ──
"2da unidad 70%" NO es 70% de descuento. Es 70% sobre la segunda unidad, o sea
~35% si comprás dos y 0% si comprás una. Tratarlo como un descuento plano
inflaría el ahorro y le haría elegir mal al usuario. Estas promos se detectan,
se reportan, y NO se aplican al total.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger(__name__)


# Bancos y billeteras reconocibles en el texto del teaser.
# El orden importa: las claves más específicas van primero para que
# "banco nacion" no matchee antes que "banco nacion mi moto" (hipotético).
_BANCOS = [
    ("Banco Nación",      ("banco nacion", "bna", "modo bna")),
    ("Banco Galicia",     ("galicia",)),
    ("Banco Santander",   ("santander",)),
    ("Banco Provincia",   ("banco provincia", "bapro", "cuenta dni")),
    ("Banco Ciudad",      ("banco ciudad",)),
    ("BBVA",              ("bbva", "frances")),
    ("Macro",             ("macro",)),
    ("ICBC",              ("icbc",)),
    ("Brubank",           ("brubank",)),
    ("Uala",              ("uala", "ualá")),
    ("Mercado Pago",      ("mercado pago", "mercadopago")),
    ("MODO",              ("modo",)),
    ("Naranja X",         ("naranja",)),
    # 22/12: bancos sumados al catálogo de la pantalla
    ("Banco Credicoop",   ("credicoop",)),
    ("Banco Patagonia",   ("patagonia",)),
    ("Carrefour Banco",   ("carrefour banco", "tarjeta carrefour")),
    ("Personal Pay",      ("personal pay",)),
]

# Promos por unidad: el descuento NO se aplica al total de la canasta.
def _sin_acentos(t: str) -> str:
    """El sitio escribe "Banco Nación"; las claves de _BANCOS van sin acento."""
    for a, b in (("á","a"), ("é","e"), ("í","i"), ("ó","o"), ("ú","u"), ("ü","u")):
        t = t.replace(a, b)
    return t


_RE_MULTI_UNIDAD = re.compile(
    r"(2da|2do|segunda|segundo|3ra|3er|tercera|tercer)\s*(unidad|u\.)?"
    r"|(\d+\s*x\s*\d+)"                    # 2x1, 3x2
    r"|(lleva|llevando)\s*\d+",
    re.IGNORECASE,
)

_RE_PCT = re.compile(r"(?<!\d)(\d{1,3}(?:[.,]\d+)?)\s*%")
_RE_CUOTAS = re.compile(r"(\d{1,2})\s*cuotas?\s*(sin\s*inter[eé]s|s/?i)?", re.IGNORECASE)
# 22/12 (3ra vuelta): tope y días escritos en el teaser ("Tope $10.000", "Jueves").
_RE_TOPE = re.compile(r"tope[^$\d]{0,30}\$?\s*(\d{1,3}(?:\.\d{3})+|\d+)", re.IGNORECASE)
_DIAS = {"lunes": 0, "martes": 1, "miercoles": 2, "jueves": 3, "viernes": 4,
         "sabado": 5, "domingo": 6}
_RE_DIAS = re.compile(r"\b(lunes|martes|miercoles|jueves|viernes|sabado|domingo)s?\b")


def _tope(texto: str) -> float:
    m = _RE_TOPE.search(texto)
    return float(m.group(1).replace(".", "")) if m else 0.0


def _dias(bajo_sin_acentos: str) -> list[int]:
    return sorted({_DIAS[m.group(1)] for m in _RE_DIAS.finditer(bajo_sin_acentos)})


@dataclass
class PromoSitio:
    """Una promo leída del sitio de la cadena."""
    nombre: str
    cadena: str
    descuento_pct: Optional[float] = None
    cuotas_sin_interes: int = 0
    banco: Optional[str] = None
    # "descuento" se aplica al total; "multi_unidad" y "cuotas" solo se informan.
    tipo: str = "descuento"
    productos: list[str] = field(default_factory=list)
    tope_reintegro: float = 0.0                              # 0 = el teaser no dice tope
    dias_semana: list[int] = field(default_factory=list)     # [] = el teaser no dice día

    @property
    def aplicable_al_total(self) -> bool:
        return self.tipo == "descuento" and bool(self.descuento_pct)

    def vale_el_dia(self, dia: Optional[int], dia_hoy: Optional[int]) -> bool:
        """
        Si el teaser dice el día, vale ese día. Si no lo dice, es la promo que el sitio
        muestra HOY: no se puede suponer que el jueves siga (22/12, 3ra vuelta).
        Sin `dia` (o sin `dia_hoy`) no filtra, como antes.
        """
        if dia is None:
            return True
        if self.dias_semana:
            return dia in self.dias_semana
        return dia_hoy is None or dia == dia_hoy


def parsear_teaser(texto: str, cadena: str) -> Optional[PromoSitio]:
    """
    Convierte el nombre de un teaser en una promo estructurada.
    Devuelve None si no se le puede sacar nada útil.
    """
    if not texto or not texto.strip():
        return None
    t = texto.strip()
    bajo = _sin_acentos(t.lower())

    banco = next((nombre for nombre, claves in _BANCOS
                  if any(c in bajo for c in claves)), None)

    m_pct = _RE_PCT.search(t)
    pct = float(m_pct.group(1).replace(",", ".")) if m_pct else None

    m_cuotas = _RE_CUOTAS.search(t)
    cuotas = int(m_cuotas.group(1)) if m_cuotas and m_cuotas.group(2) else 0

    # Multi-unidad: se informa, no se aplica. Ver la nota del encabezado.
    if _RE_MULTI_UNIDAD.search(bajo):
        return PromoSitio(nombre=t, cadena=cadena, descuento_pct=pct,
                          banco=banco, tipo="multi_unidad")

    if pct is not None:
        # Un "descuento" de 100% o más es un dato corrupto, no una oferta.
        if not (0 < pct < 100):
            log.warning("[promos_sitio] descuento fuera de rango en %r: %s%%", t, pct)
            return None
        return PromoSitio(nombre=t, cadena=cadena, descuento_pct=pct,
                          banco=banco, tipo="descuento",
                          tope_reintegro=_tope(bajo), dias_semana=_dias(bajo))

    if cuotas > 0:
        return PromoSitio(nombre=t, cadena=cadena, cuotas_sin_interes=cuotas,
                          banco=banco, tipo="cuotas")

    return None


def _aviso_teasers(vistos: int, parseados: int, descartados: list) -> Optional[str]:
    """Análogo a `precios_vtex._aviso()`: el contador en una frase, o None."""
    if not vistos or not descartados:
        return None
    if not parseados:
        return (f"No se pudo interpretar ninguno de los {vistos} descuentos publicados "
                f"por los sitios: probablemente cambió el formato.")
    return (f"{len(descartados)} de {vistos} descuentos publicados no se pudieron "
            f"interpretar.")


def extraer(precios: dict) -> tuple[dict[str, list[PromoSitio]], dict]:
    """
    Junta las promos del sitio desde el dict de precios, agrupadas por cadena.

    Devuelve `(por_cadena, meta)`, con la misma forma que
    `precios_vtex.buscar_precios_online()`. `meta` cuenta los teasers que no se
    pudieron interpretar, porque sin eso "esta cadena no tiene promos hoy" y
    "dejamos de entender lo que publica el sitio" se ven idénticos — y el
    segundo hace que la app caiga a PROMOS_DEFAULT, que puede estar vencida, y
    calcule un reintegro con un descuento que ya no existe. Es exactamente lo
    que pasó con `<Name>k__BackingField`.

    `precios` es la salida de precios_vtex.buscar_precios_online(): las entradas
    traen `promos` (los Teasers). Las del SEPA no, así que devuelve {} y el
    sistema cae solo al comportamiento anterior.
    """
    por_cadena: dict[str, dict[str, PromoSitio]] = {}
    vistos = 0
    descartados: list[str] = []

    for (cadena, producto), entry in precios.items():
        for texto in (entry.get("promos") or []):
            vistos += 1
            p = parsear_teaser(texto, cadena)
            if not p:
                descartados.append(texto)
                continue
            vistas = por_cadena.setdefault(cadena, {})
            if p.nombre in vistas:
                vistas[p.nombre].productos.append(producto)
            else:
                p.productos = [producto]
                vistas[p.nombre] = p

    parseados = vistos - len(descartados)
    # Un ERROR agregado, no uno por teaser: con una canasta grande serían cientos.
    if vistos and not parseados:
        log.error("[promos_sitio] 0 de %d teasers interpretados — ¿cambió el formato? "
                  "Ejemplos: %s", vistos, descartados[:3])
    elif descartados:
        log.error("[promos_sitio] %d de %d teasers descartados. Ejemplos: %s",
                  len(descartados), vistos, descartados[:3])

    meta = {
        "teasers_vistos": vistos,
        "teasers_parseados": parseados,
        "teasers_descartados": len(descartados),
        "muestra_descartados": descartados[:3],
        "aviso": _aviso_teasers(vistos, parseados, descartados),
    }
    return ({c: sorted(v.values(), key=lambda p: -(p.descuento_pct or 0))
             for c, v in por_cadena.items()}, meta)


def _clave_banco(nombre: Optional[str]) -> str:
    """
    Clave comparable de un banco: sin acentos, en minúsculas y sin el "banco "
    del principio. El sitio escribe "Macro" y "Uala"; la pantalla de bancos
    (`BANCOS_CATALOGO` en main.py) escribe "Banco Macro" y "Ualá".
    """
    t = _sin_acentos((nombre or "").strip().lower())
    return t[len("banco "):] if t.startswith("banco ") else t


def filtrar_para_usuario(promos_por_cadena: dict[str, list[PromoSitio]],
                         bancos_usuario) -> dict[str, list[PromoSitio]]:
    """
    Deja solo las promos del sitio que el usuario puede usar (22/12).

    Un teaser con banco ("20% con Banco Nación") cuenta solo si ese banco está
    entre los que el usuario eligió. Un teaser sin banco (descuento del súper
    para todos) cuenta siempre. Antes se aplicaban todos: alguien sin cuenta en
    el Nación veía el 20% del Nación descontado de su total, y además esa promo
    tapaba la manual de un banco que sí tenía.

    La precedencia "el sitio le gana a lo manual" no cambia: rige entre las
    promos que le sirven al usuario. Una cadena que se queda sin promos acá
    vuelve al fallback manual, como una cadena de la que el sitio no dijo nada.
    """
    claves = {_clave_banco(b) for b in (bancos_usuario or []) if b}
    filtradas: dict[str, list[PromoSitio]] = {}
    for cadena, promos in (promos_por_cadena or {}).items():
        utiles = [p for p in promos if not p.banco or _clave_banco(p.banco) in claves]
        if utiles:
            filtradas[cadena] = utiles
    return filtradas


def reintegro_para(cadena: str, promos: list[PromoSitio],
                   detalle_cadena: list[dict], dia: Optional[int] = None,
                   dia_hoy: Optional[int] = None) -> tuple[Optional[str], float, int, Optional[str]]:
    """
    Mejor promo del sitio para una cadena.

    Devuelve (nombre, reintegro, cuotas, banco).

    El reintegro se calcula SOLO sobre los productos que efectivamente traen esa
    promo, no sobre el total de la canasta: un teaser es por producto. Aplicarlo
    al total inflaría el ahorro de una canasta donde solo un ítem está en oferta.
    """
    if not promos:
        return None, 0.0, 0, None

    # Subtotal por producto, de lo que ya calculó _analizar.
    subtotales = {d["producto"]: d.get("subtotal", 0.0)
                  for d in detalle_cadena if d.get("ok")}

    mejor_nombre, mejor_r, mejor_banco = None, 0.0, None
    for p in promos:
        if not p.aplicable_al_total:
            continue
        if not p.vale_el_dia(dia, dia_hoy):
            continue
        base = sum(subtotales.get(prod, 0.0) for prod in p.productos)
        r = base * (p.descuento_pct / 100)
        if p.tope_reintegro > 0:
            r = min(r, p.tope_reintegro)     # 22/12 (3ra vuelta): antes no tenía tope
        if r > mejor_r:
            mejor_r, mejor_nombre, mejor_banco = r, p.nombre, p.banco

    if mejor_nombre:
        return mejor_nombre, round(mejor_r, 2), 0, mejor_banco

    # Sin descuento en pesos: informar la mejor de cuotas, o la multi-unidad.
    cuotas = [p for p in promos if p.tipo == "cuotas" and p.cuotas_sin_interes > 0]
    if cuotas:
        mejor = max(cuotas, key=lambda p: p.cuotas_sin_interes)
        return mejor.nombre, 0.0, mejor.cuotas_sin_interes, mejor.banco

    if promos:
        return promos[0].nombre, 0.0, 0, promos[0].banco

    return None, 0.0, 0, None


def a_json(promos_por_cadena: dict[str, list[PromoSitio]]) -> dict:
    """Serializa para la respuesta de la API."""
    return {
        cadena: [{
            "nombre": p.nombre,
            "descuento_pct": p.descuento_pct,
            "cuotas_sin_interes": p.cuotas_sin_interes,
            "banco": p.banco,
            "tipo": p.tipo,
            "aplicable_al_total": p.aplicable_al_total,
            "tope_reintegro": p.tope_reintegro,
            "dias_semana": p.dias_semana,
            "productos": sorted(set(p.productos)),
        } for p in lista]
        for cadena, lista in promos_por_cadena.items()
    }
