"""
22/12: "buscar el mejor día de la semana" con los bancos del usuario. Sin red.

POR QUÉ EXISTE.
Debajo de cada día la app mostraba cuántas promos había, de todos los bancos. El
usuario quiere saber qué día y en qué súper le sale más barata SU lista con SUS
bancos. `_mejor_dia_semana` recorre los próximos 7 días con los precios de la
consulta y las promos de cada día.
"""
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests import cache_temporal
cache_temporal.fijar()    # antes de importar main
import main

# Martes 22/12/2026 (weekday 1).
MARTES = datetime(2026, 12, 22, 10, 0)


def _escenario():
    canasta = [{"nombre": "A", "cantidad": 1, "unidad": "unidad"},
               {"nombre": "B", "cantidad": 1, "unidad": "unidad"}]
    e = lambda p: {"precio_min": p, "precio_por_100u": None}
    precios = {("Día", "A"): e(1000.0), ("Día", "B"): e(1000.0),
               ("Coto", "A"): e(1100.0), ("Coto", "B"): e(1000.0)}
    return canasta, precios


def _calcular(promos, desde=MARTES):
    canasta, precios = _escenario()
    opt = main._canasta_optima(canasta, precios)
    return main._mejor_dia_semana(canasta, precios, promos, None, opt, desde=desde)


def test_sin_promos_no_hay_mejor_dia():
    assert _calcular([]) is None


def test_gana_el_dia_de_la_promo():
    # Jueves (3): 25% en Coto. El resto de la semana gana Día (2000).
    promo = [{"nombre": "Coto jueves 25%", "banco": "X", "descuento_pct": 25, "tope_reintegro": 0,
              "cadenas_aplica": ["Coto"], "dias_semana": [3], "vigente_hasta": "2026-12-31"}]
    r = _calcular(promo)
    assert len(r["dias"]) == 7
    assert r["dias"][0]["dia"] == 1 and r["dias"][0]["cadena"] == "Día"
    m = r["mejor"]
    assert (m["dia"], m["cadena"], m["total_final"], m["fecha"]) == (3, "Coto", 1575.0, "24/12"), m
    assert r["ahorro_vs_hoy"] == 425.0


def test_una_promo_vencida_ese_dia_no_cuenta():
    # Desde el martes 29/12 el jueves es 31/12, y la promo vence el 30/12.
    promo = [{"nombre": "Coto jueves 25%", "banco": "X", "descuento_pct": 25, "tope_reintegro": 0,
              "cadenas_aplica": ["Coto"], "dias_semana": [3], "vigente_hasta": "2026-12-30"}]
    r = _calcular(promo, desde=datetime(2026, 12, 29, 10, 0))
    jueves = [f for f in r["dias"] if f["dia"] == 3][0]
    assert jueves["fecha"] == "31/12" and jueves["cadena"] == "Día", jueves
    assert r["ahorro_vs_hoy"] == 0.0


def test_a_igual_total_gana_el_dia_mas_cercano():
    promo = [{"nombre": "todos los días", "banco": "X", "descuento_pct": 10, "tope_reintegro": 0,
              "cadenas_aplica": ["Día"], "dias_semana": [], "vigente_hasta": "2026-12-31"}]
    r = _calcular(promo)
    assert r["mejor"]["en_dias"] == 0 and r["ahorro_vs_hoy"] == 0.0


def test_un_super_incompleto_no_gana():
    canasta, precios = _escenario()
    precios[("Vea", "A")] = {"precio_min": 100.0, "precio_por_100u": None}   # le falta B
    promo = [{"nombre": "Vea 50%", "banco": "X", "descuento_pct": 50, "tope_reintegro": 0,
              "cadenas_aplica": ["Vea"], "dias_semana": [], "vigente_hasta": "2026-12-31"}]
    opt = main._canasta_optima(canasta, precios)
    r = main._mejor_dia_semana(canasta, precios, promo, None, opt, desde=MARTES)
    # A Vea le falta B: aunque con el 50% sea "más barato", no compite solo.
    # ✏️ 22/12 (3ra vuelta): el viernes 25/12 es Navidad, cerrado, sin cadena.
    # ✏️ 22/12 (5ta vuelta): repartida (A en Vea, B en Día) da 1050 contra 2000, pero
    # ahorra 950, menos que AHORRO_MIN_DIVIDIR: sigue ganando un súper solo.
    assert r and all(f["cadena"] in ("Día", "Coto") for f in r["dias"] if not f.get("cerrado")), r
    assert all(f["un_super"]["cadena"] == "Día" for f in r["dias"] if f["cadena"]), r



# ── 22/12 (5ta vuelta): la compra más barata mirando todos los súper ──
def _escenario_reparto():
    # A es barata en Vea y B en Coto; nadie tiene las dos baratas.
    canasta = [{"nombre": "A", "cantidad": 1, "unidad": "unidad"},
               {"nombre": "B", "cantidad": 1, "unidad": "unidad"}]
    e = lambda p: {"precio_min": p, "precio_por_100u": None}
    precios = {("Vea", "A"): e(5000.0), ("Vea", "B"): e(9000.0),
               ("Coto", "A"): e(9000.0), ("Coto", "B"): e(5000.0)}
    return canasta, precios


def test_repartir_gana_si_ahorra_lo_suficiente():
    # Promo chica en Día que no tiene nada: hace falta alguna promo para que haya mejor día.
    promo = [{"nombre": "Día 10%", "banco": "X", "descuento_pct": 10, "tope_reintegro": 0,
              "cadenas_aplica": ["Día"], "dias_semana": [], "vigente_hasta": "2026-12-31"}]
    canasta, precios = _escenario_reparto()
    opt = main._canasta_optima(canasta, precios)
    r = main._mejor_dia_semana(canasta, precios, promo, None, opt, desde=MARTES)
    hoy = r["dias"][0]
    # Un súper solo: 14.000. Repartida: 10.000, ahorra 4.000.
    assert hoy["cadenas"] == ["Coto", "Vea"] and hoy["total_final"] == 10000.0, hoy
    assert hoy["un_super"]["total_final"] == 14000.0, hoy
    assert {p["cadena"]: p["productos"] for p in hoy["partes"]} == {"Vea": ["A"], "Coto": ["B"]}, hoy


def test_la_promo_puede_juntar_todo_en_un_super():
    # Jueves 50% en Vea: todo en Vea da 7.000, menos que repartir (10.000 o 7.500).
    promo = [{"nombre": "Vea jueves 50%", "banco": "X", "descuento_pct": 50, "tope_reintegro": 0,
              "cadenas_aplica": ["Vea"], "dias_semana": [3], "vigente_hasta": "2026-12-31"}]
    canasta, precios = _escenario_reparto()
    opt = main._canasta_optima(canasta, precios)
    r = main._mejor_dia_semana(canasta, precios, promo, None, opt, desde=MARTES)
    m = r["mejor"]
    assert (m["dia"], m["cadena"], m["total_final"]) == (3, "Vea", 7000.0), m
    assert r["ahorro_vs_hoy"] == 3000.0, r


def test_la_compra_minima_cuenta_al_repartir():
    # 30% en Coto desde $12.000: solo B en Coto (5.000) no llega; todo en Coto
    # (14.000) sí y da 9.800, menos que repartir sin promo (10.000).
    promo = [{"nombre": "Coto 30%", "banco": "X", "descuento_pct": 30, "tope_reintegro": 0,
              "compra_minima": 12000, "cadenas_aplica": ["Coto"], "dias_semana": [],
              "vigente_hasta": "2026-12-31"}]
    canasta, precios = _escenario_reparto()
    opt = main._canasta_optima(canasta, precios)
    r = main._mejor_dia_semana(canasta, precios, promo, None, opt, desde=MARTES)
    hoy = r["dias"][0]
    assert hoy["cadena"] == "Coto" and hoy["total_final"] == 9800.0, hoy


def test_un_producto_que_un_solo_super_no_tiene():
    # Ningún súper tiene las dos: antes no había mejor día; ahora se reparte.
    canasta = [{"nombre": "A", "cantidad": 1, "unidad": "unidad"},
               {"nombre": "B", "cantidad": 1, "unidad": "unidad"}]
    e = lambda p: {"precio_min": p, "precio_por_100u": None}
    precios = {("Vea", "A"): e(1000.0), ("Coto", "B"): e(1000.0)}
    promo = [{"nombre": "Coto 10%", "banco": "X", "descuento_pct": 10, "tope_reintegro": 0,
              "cadenas_aplica": ["Coto"], "dias_semana": [], "vigente_hasta": "2026-12-31"}]
    opt = main._canasta_optima(canasta, precios)
    r = main._mejor_dia_semana(canasta, precios, promo, None, opt, desde=MARTES)
    hoy = r["dias"][0]
    assert hoy["cadenas"] == ["Coto", "Vea"] and hoy["total_final"] == 1900.0, hoy
    assert hoy["un_super"] is None, hoy


# ── 22/12 (4ta vuelta): "voy cualquier día" ─────────────────────
def test_elegir_dia_da_la_fecha_completa_del_mejor():
    promo = [{"nombre": "Coto jueves 25%", "banco": "X", "descuento_pct": 25, "tope_reintegro": 0,
              "cadenas_aplica": ["Coto"], "dias_semana": [3], "vigente_hasta": "2026-12-31"}]
    e = main._elegir_dia(_calcular(promo), desde=MARTES)
    assert (e["dia"], e["fecha_iso"], e["en_dias"], e["cadena"]) == (3, "2026-12-24", 2, "Coto"), e
    assert e["ahorro_vs_hoy"] == 425.0


def test_elegir_dia_sin_mejor_dia_es_none():
    assert main._elegir_dia(None) is None
    assert main._elegir_dia(_calcular([])) is None


if __name__ == "__main__":
    import logging
    logging.disable(logging.INFO)
    fallos = 0
    for nombre, fn in sorted(globals().items()):
        if nombre.startswith("test_") and callable(fn):
            try:
                fn(); print(f"  PASS  {nombre}")
            except Exception as e:
                fallos += 1; print(f"  FAIL  {nombre}: {type(e).__name__}: {e}")
    print(f"\n{'TODO OK' if not fallos else str(fallos)+' FALLOS'}")
    raise SystemExit(1 if fallos else 0)
