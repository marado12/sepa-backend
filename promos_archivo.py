"""
Promos bancarias cargadas a mano, leídas de `data/promos.json` (22/12/2026).

Antes vivían en `PROMOS_DEFAULT`, dentro de main.py: cargar las de un mes nuevo era tocar
código. Ahora se edita el JSON (las instrucciones están en el propio archivo y en
docs/DECISIONES.md) y main.py arma `PROMOS_DEFAULT` con `cargar()`, con la misma forma
que tenía la tabla vieja.

Atajos que el archivo permite y que `cargar()` expande:
  - `"modo": true`         -> banco "MODO", la lista de bancos adheridos, via "modo",
                              medios débito/crédito/prepaga y la letra chica de MODO
                              (salvo que la promo traiga la suya).
  - `"excluye": "frescos"` -> la lista de palabras de frescos (carnicería, frutas, etc.).
  - `"dias_semana"`        -> acepta "lunes", "martes", ... o 0-6 (0 = lunes).
  - `"confirmada": false`  -> la promo queda en el archivo pero NO se carga. Sirve para
                              dejar preparada una promo que todavía no se publicó.
  - claves que empiezan con "_" (por ejemplo `"_fuente"`) son notas: no se cargan.

Solo stdlib, a propósito: se puede validar el archivo sin pandas ni FastAPI
(`python promos_archivo.py`).
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone

RUTA_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "promos.json")

DIAS = {"lunes": 0, "martes": 1, "miercoles": 2, "miércoles": 2, "jueves": 3,
        "viernes": 4, "sabado": 5, "sábado": 5, "domingo": 6}
MEDIOS = {"debito", "credito", "prepaga", "cuenta"}
MARCAS = {"visa", "mastercard", "amex", "cabal", "maestro"}
MEDIOS_MODO = ["debito", "credito", "prepaga"]

# Las claves que entiende el resto del backend (y las que solo existen en el archivo).
CLAVES = {"nombre", "banco", "bancos", "via", "medios", "marcas", "descuento_pct",
          "tope_reintegro", "compra_minima", "cadenas_aplica", "dias_semana",
          "vigente_desde", "vigente_hasta", "letra_chica", "excluye",
          "solo_productos_seleccionados", "cuotas_sin_interes"}
CLAVES_ARCHIVO = {"modo", "confirmada"}
NUMEROS = ("descuento_pct", "tope_reintegro", "compra_minima")
_FECHA = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class PromosInvalidas(ValueError):
    """El archivo tiene errores. El mensaje los lista todos, uno por línea."""


def _fecha_ok(s) -> bool:
    if not isinstance(s, str) or not _FECHA.match(s):
        return False
    try:
        date.fromisoformat(s)
    except ValueError:
        return False
    return True


def _dia(d):
    if isinstance(d, bool):
        return None
    if isinstance(d, int):
        return d if 0 <= d <= 6 else None
    if isinstance(d, str):
        return DIAS.get(d.strip().lower())
    return None


def _expandir(p: dict, i: int, errores: list, *, bancos_modo, letra_chica_modo,
              excluye_frescos, cadenas_validas, bancos_validos) -> dict | None:
    donde = f"promo {i + 1} ({p.get('nombre', 'sin nombre')!r})"
    if not isinstance(p, dict):
        errores.append(f"promo {i + 1}: no es un objeto {{...}}")
        return None

    raras = [k for k in p if not k.startswith("_") and k not in CLAVES | CLAVES_ARCHIVO]
    if raras:
        errores.append(f"{donde}: campos desconocidos {raras} (¿error de tipeo?)")

    q = {}
    if p.get("modo") is True:
        q.update({"banco": "MODO", "bancos": list(bancos_modo), "via": "modo",
                  "medios": list(MEDIOS_MODO)})
    for k, v in p.items():
        if k.startswith("_") or k in CLAVES_ARCHIVO:
            continue
        q[k] = v
    if p.get("modo") is True and "letra_chica" not in p:
        q["letra_chica"] = letra_chica_modo

    # Nombre y banco
    if not isinstance(q.get("nombre"), str) or not q["nombre"].strip():
        errores.append(f"{donde}: falta 'nombre'")
    if not isinstance(q.get("banco"), str) or not q["banco"].strip():
        errores.append(f"{donde}: falta 'banco' (o \"modo\": true)")
    elif bancos_validos is not None and q["banco"] != "MODO" and q["banco"] not in bancos_validos:
        errores.append(f"{donde}: banco {q['banco']!r} no está en el catálogo de bancos de la app")

    # Números
    if "descuento_pct" not in q:
        errores.append(f"{donde}: falta 'descuento_pct'")
    for k in NUMEROS:
        if k in q:
            v = q[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                errores.append(f"{donde}: {k!r} tiene que ser un número >= 0")
            else:
                q[k] = float(v)
    if isinstance(q.get("descuento_pct"), float) and q["descuento_pct"] > 100:
        errores.append(f"{donde}: 'descuento_pct' mayor a 100")
    if "cuotas_sin_interes" in q and (isinstance(q["cuotas_sin_interes"], bool)
                                      or not isinstance(q["cuotas_sin_interes"], int)):
        errores.append(f"{donde}: 'cuotas_sin_interes' tiene que ser un entero")

    # Cadenas y días
    cad = q.get("cadenas_aplica")
    if not isinstance(cad, list) or not cad:
        errores.append(f"{donde}: 'cadenas_aplica' tiene que ser una lista con al menos un súper")
    elif cadenas_validas is not None:
        malas = [c for c in cad if c not in cadenas_validas]
        if malas:
            errores.append(f"{donde}: súper desconocidos {malas}; valen {sorted(cadenas_validas)}")
    dias = q.get("dias_semana")
    if not isinstance(dias, list):
        errores.append(f"{donde}: 'dias_semana' tiene que ser una lista ([] = todos los días)")
    else:
        conv = [_dia(d) for d in dias]
        if None in conv:
            errores.append(f"{donde}: día inválido en {dias}; usá lunes..domingo o 0..6")
        else:
            q["dias_semana"] = conv

    # Medios y marcas
    for k, validos in (("medios", MEDIOS), ("marcas", MARCAS)):
        if k in q:
            v = q[k]
            if not isinstance(v, list) or any(x not in validos for x in v):
                errores.append(f"{donde}: {k!r} solo acepta {sorted(validos)}")

    # Exclusiones
    if q.get("excluye") == "frescos":
        q["excluye"] = list(excluye_frescos)
    elif "excluye" in q and not (isinstance(q["excluye"], list)
                                 and all(isinstance(x, str) for x in q["excluye"])):
        errores.append(f"{donde}: 'excluye' tiene que ser \"frescos\" o una lista de palabras")

    # Fechas
    hasta, desde = q.get("vigente_hasta"), q.get("vigente_desde")
    if not _fecha_ok(hasta):
        errores.append(f"{donde}: 'vigente_hasta' falta o no es AAAA-MM-DD")
    if desde is not None and not _fecha_ok(desde):
        errores.append(f"{donde}: 'vigente_desde' no es AAAA-MM-DD")
    if _fecha_ok(hasta) and _fecha_ok(desde) and desde > hasta:
        errores.append(f"{donde}: 'vigente_desde' es posterior a 'vigente_hasta'")

    if "confirmada" in p and not isinstance(p["confirmada"], bool):
        errores.append(f"{donde}: 'confirmada' tiene que ser true o false")
    return q


def cargar(ruta: str | None = None, *, bancos_modo, letra_chica_modo, excluye_frescos,
           cadenas_validas=None, bancos_validos=None, incluir_no_confirmadas=False) -> list[dict]:
    """
    Lee y valida el archivo. Devuelve las promos expandidas, en el orden del archivo,
    sin las `"confirmada": false` (salvo `incluir_no_confirmadas`).
    Si hay errores levanta `PromosInvalidas` con todos juntos: mejor saber todo de una.
    """
    ruta = ruta or RUTA_DEFAULT
    try:
        with open(ruta, encoding="utf-8") as f:
            datos = json.load(f)
    except json.JSONDecodeError as e:
        raise PromosInvalidas(f"{ruta}: el JSON está mal escrito (línea {e.lineno}, "
                              f"columna {e.colno}): {e.msg}") from e
    promos = datos.get("promos") if isinstance(datos, dict) else None
    if not isinstance(promos, list):
        raise PromosInvalidas(f"{ruta}: falta la lista \"promos\"")

    errores: list[str] = []
    salida, nombres = [], set()
    for i, p in enumerate(promos):
        q = _expandir(p, i, errores, bancos_modo=bancos_modo, letra_chica_modo=letra_chica_modo,
                      excluye_frescos=excluye_frescos, cadenas_validas=cadenas_validas,
                      bancos_validos=bancos_validos)
        if q is None:
            continue
        nombre = q.get("nombre")
        if nombre in nombres:
            errores.append(f"promo {i + 1}: nombre repetido {nombre!r} (cada promo con su nombre)")
        nombres.add(nombre)
        if p.get("confirmada") is False and not incluir_no_confirmadas:
            continue
        salida.append(q)
    if errores:
        raise PromosInvalidas("\n".join(errores))
    return salida


if __name__ == "__main__":
    # Chequeo rápido sin levantar el backend: `python promos_archivo.py [ruta]`.
    ruta = sys.argv[1] if len(sys.argv) > 1 else None
    try:
        todas = cargar(ruta, bancos_modo=[], letra_chica_modo="", excluye_frescos=[],
                       incluir_no_confirmadas=True)
        activas = cargar(ruta, bancos_modo=[], letra_chica_modo="", excluye_frescos=[])
    except PromosInvalidas as e:
        print("El archivo de promos tiene errores:\n" + str(e))
        sys.exit(1)
    # 23/12: hora argentina, como main._hoy(). Con date.today() (UTC en Render y en la CI)
    # el chequeo daba por vencidas las promos desde las 21 del último día.
    hoy = datetime.now(timezone(timedelta(hours=-3))).strftime("%Y-%m-%d")
    vigentes = [p for p in activas if p["vigente_hasta"] >= hoy]
    print(f"OK: {len(todas)} promos en el archivo, {len(activas)} confirmadas, "
          f"{len(vigentes)} sin vencer al {hoy}.")
    if vigentes:
        print("La última vence el", max(p["vigente_hasta"] for p in vigentes))
