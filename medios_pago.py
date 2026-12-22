"""
Con qué paga el usuario y qué promos le sirven (22/12).

Antes cada banco guardado tenía solo `medios` ("credito", "debito", "billetera") y
cada promo un solo `banco`. Eso dejaba afuera dos cosas que cambian el descuento:

1. Las promos de MODO no son de un banco. "20% en ChangoMás los lunes" vale para
   ~19 bancos adheridos (Nación, Galicia, Santander, BBVA, Macro, ICBC...), pagando
   por MODO con débito, crédito o prepaga de ese banco. La tabla las tenía como
   "BNA 20%": alguien con Galicia no las veía, y alguien con Nación solo las veía
   si marcaba crédito.
2. La marca y el tipo de tarjeta. MODO por NFC acepta solo Visa en varios bancos;
   Cuenta DNI en Carrefour vale con la app (dinero en cuenta) y NO con la Visa
   débito; Mercado Pago descuenta con dinero en cuenta y no con tarjeta.

Este módulo es solo stdlib a propósito: se testea sin FastAPI ni pandas.

FORMA DE UNA PROMO (campos nuevos, todos opcionales; las viejas siguen andando)
    "banco":    "Banco Nación" | "MODO" | ...   quién la da (para mostrar)
    "bancos":   ["Banco Nación", ...]           con qué bancos vale (MODO). Si falta, vale [banco].
    "medios":   ["debito","credito","prepaga","cuenta"]   "cuenta" = dinero en cuenta / saldo de la app.
                Si falta, se usa el viejo "medio" ("credito"|"debito"|"billetera"|"cualquiera").
    "marcas":   ["visa","mastercard",...]       si falta, cualquier marca.
    "via":      "modo" | "app" | "tarjeta"      cómo hay que pagar (se muestra al usuario).
    "solo_productos_seleccionados": True        no se descuenta del total (como "2da unidad").
    "letra_chica": "..."                        texto corto que ve el usuario.

FORMA DE UN BANCO DEL USUARIO (lo que manda el front en `bancos_seleccionados`)
    {"banco_id": "Banco Galicia",
     "medios": ["debito","credito"],            # lo de siempre; "billetera" = "cuenta"
     "tarjetas": [{"tipo": "credito", "marca": "visa"}, {"tipo": "debito", "marca": "visa"}],
     "usa_modo": True}
    `tarjetas` es opcional: sin marca se asume que la promo puede servirle (y el
    front avisa "verificá la marca"). `usa_modo` en False saca las promos de MODO.
"""
from __future__ import annotations

MEDIOS = ("debito", "credito", "prepaga", "cuenta")
MARCAS = ("visa", "mastercard", "amex", "cabal", "maestro")

# El viejo campo "medio" de la promo, traducido a la lista nueva.
_MEDIO_VIEJO = {
    "credito": ["credito"],
    "debito": ["debito"],
    "billetera": ["cuenta"],
    "cualquiera": list(MEDIOS),
}
# Lo que el usuario declaraba antes en "medios".
_MEDIO_USUARIO = {"credito": "credito", "debito": "debito", "billetera": "cuenta",
                  "cuenta": "cuenta", "prepaga": "prepaga"}


def _get(b, campo, defecto=None):
    """Acepta dicts y modelos de pydantic."""
    if isinstance(b, dict):
        return b.get(campo, defecto)
    return getattr(b, campo, defecto)


def bancos_de(promo: dict) -> list[str]:
    return list(promo.get("bancos") or ([promo["banco"]] if promo.get("banco") else []))


def medios_de(promo: dict) -> list[str]:
    if promo.get("medios"):
        return list(promo["medios"])
    return _MEDIO_VIEJO.get(promo.get("medio", "cualquiera"), list(MEDIOS))


def _medios_usuario(banco) -> dict[str, set[str]]:
    """{medio: {marcas}} que tiene el usuario en ese banco. Marca vacía = no la dijo."""
    res: dict[str, set[str]] = {}
    for t in _get(banco, "tarjetas", None) or []:
        tipo = _MEDIO_USUARIO.get(_get(t, "tipo", ""), None)
        if tipo:
            marca = (_get(t, "marca", "") or "").lower()
            res.setdefault(tipo, set())
            if marca:
                res[tipo].add(marca)
    for m in _get(banco, "medios", None) or []:
        tipo = _MEDIO_USUARIO.get(m)
        if tipo:
            res.setdefault(tipo, set())
    return res


def banco_que_la_usa(promo: dict, bancos_usuario) -> str | None:
    """
    El primer banco del usuario con el que puede pagar esta promo, o None.

    Reglas: el banco tiene que estar entre los de la promo; si la promo es de MODO,
    el usuario no tiene que haber dicho que no usa MODO; tiene que tener alguno de
    los medios de la promo; y si la promo pide marca y el usuario dijo las marcas de
    ese medio, alguna tiene que coincidir. Un banco guardado sin medios ni tarjetas
    (formato viejo) no restringe nada, como antes.
    """
    permitidos = set(bancos_de(promo))
    medios_p = set(medios_de(promo))
    marcas_p = {m.lower() for m in promo.get("marcas") or []}
    for b in bancos_usuario or []:
        if _get(b, "banco_id") not in permitidos:
            continue
        if promo.get("via") == "modo" and _get(b, "usa_modo", True) is False:
            continue
        tiene = _medios_usuario(b)
        if not tiene:
            return _get(b, "banco_id")          # sin datos: no restringe (como antes)
        for medio in medios_p & set(tiene):
            marcas_u = tiene[medio]
            if not marcas_p or not marcas_u or marcas_p & marcas_u:
                return _get(b, "banco_id")
    return None


def filtrar_promos(promos: list[dict], bancos_usuario) -> list[dict]:
    """Las promos que el usuario puede usar, con `banco_usuario` = con qué banco paga."""
    res = []
    for p in promos:
        b = banco_que_la_usa(p, bancos_usuario)
        if b:
            res.append({**p, "banco_usuario": b})
    return res


def promos_del_banco(promos: list[dict], banco_id: str) -> list[dict]:
    """Las promos en las que figura este banco (propias o de MODO), para la pantalla de bancos."""
    return [p for p in promos if banco_id in bancos_de(p)]


def descontable(promo: dict) -> bool:
    """¿Se puede descontar del total de la canasta? No si es solo en productos seleccionados."""
    return not promo.get("solo_productos_seleccionados")
