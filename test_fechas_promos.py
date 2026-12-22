"""
22/12 (3ra vuelta): fechas y promos. Sin red.

- Hora argentina: Render corre en UTC y de 21 a 24 h "hoy" era mañana.
- Feriados en que cierran los súper: no se ofrecen ni cuentan en el mejor día.
- Promos del sitio: el tope y el día que escribe el teaser; sin día, valen solo hoy.
- Lo que una promo excluye (Carrefour: frescos) no suma a la base del reintegro.
- Si las promos cargadas a mano vencieron, la respuesta lo dice.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests import cache_temporal
cache_temporal.fijar()    # antes de importar main
import main
import promos_sitio

MARTES = datetime(2026, 12, 22, 10, 0)
e = lambda p: {"precio_min": p, "precio_por_100u": None}


def test_aislado():
    cache_temporal.afirmar_aislado(main)


def test_la_hora_es_la_argentina():
    utc = datetime.now(timezone.utc).replace(tzinfo=None)
    dif = utc - main._ahora()
    assert timedelta(hours=2, minutes=59) < dif < timedelta(hours=3, minutes=1), dif


def test_feriados():
    assert main._cerrado(datetime(2026, 12, 25)) == "Navidad"
    assert main._cerrado(datetime(2027, 1, 1)) == "Año Nuevo"
    assert main._cerrado(datetime(2026, 12, 24)) is None


def test_el_mejor_dia_no_es_un_feriado():
    # Viernes 25/12: 50% en Día. Cerrado: no puede ganar.
    canasta = [{"nombre": "A", "cantidad": 1, "unidad": "unidad"}]
    precios = {("Día", "A"): e(1000.0), ("Coto", "A"): e(1100.0)}
    promo = [{"nombre": "Día viernes 50%", "banco": "X", "descuento_pct": 50, "tope_reintegro": 0,
              "cadenas_aplica": ["Día"], "dias_semana": [4], "vigente_hasta": "2026-12-31"}]
    opt = main._canasta_optima(canasta, precios)
    r = main._mejor_dia_semana(canasta, precios, promo, None, opt, desde=MARTES)
    viernes = [f for f in r["dias"] if f["dia"] == 4][0]
    assert viernes["fecha"] == "25/12" and viernes["cerrado"] == "Navidad" and not viernes["cadena"]
    assert r["mejor"]["fecha"] != "25/12", r["mejor"]


def test_dias_sin_promos_cargadas_se_marcan():
    canasta = [{"nombre": "A", "cantidad": 1, "unidad": "unidad"}]
    precios = {("Día", "A"): e(1000.0)}
    promo = [{"nombre": "Día 10%", "banco": "X", "descuento_pct": 10, "tope_reintegro": 0,
              "cadenas_aplica": ["Día"], "dias_semana": [], "vigente_hasta": "2026-12-31"}]
    opt = main._canasta_optima(canasta, precios)
    r = main._mejor_dia_semana(canasta, precios, promo, None, opt,
                               desde=datetime(2026, 12, 29, 10, 0))
    por_fecha = {f["fecha"]: f for f in r["dias"]}
    assert not por_fecha["31/12"].get("sin_promos_cargadas")
    assert por_fecha["01/01"].get("cerrado") == "Año Nuevo"
    assert por_fecha["02/01"].get("sin_promos_cargadas") is True


def test_estado_de_las_promos():
    al_dia = main._estado_promos("2026-12-22")
    assert al_dia["vencidas"] is False and al_dia["cargadas_hasta"] == "2026-12-31"
    assert al_dia["vencen_en_dias"] == 9 and al_dia["aviso"] is None
    vencidas = main._estado_promos("2027-01-02")
    assert vencidas["vencidas"] is True and vencidas["aviso"], vencidas


def _teaser(texto, productos):
    p = promos_sitio.parsear_teaser(texto, "Jumbo")
    p.productos = productos
    return p


def test_promo_del_sitio_con_tope():
    p = _teaser("25% con Banco Galicia. Tope $1.000", ["A"])
    assert p.tope_reintegro == 1000.0
    detalle = [{"producto": "A", "subtotal": 10000.0, "ok": True}]
    _n, r, _c, _b = promos_sitio.reintegro_para("Jumbo", [p], detalle)
    assert r == 1000.0, r


def test_promo_del_sitio_sin_dia_vale_solo_hoy():
    p = _teaser("20% con Banco Galicia", ["A"])
    detalle = [{"producto": "A", "subtotal": 1000.0, "ok": True}]
    hoy = promos_sitio.reintegro_para("Jumbo", [p], detalle, dia=1, dia_hoy=1)
    jueves = promos_sitio.reintegro_para("Jumbo", [p], detalle, dia=3, dia_hoy=1)
    assert hoy[1] == 200.0 and jueves[1] == 0.0, (hoy, jueves)


def test_promo_del_sitio_con_dia_vale_ese_dia():
    p = _teaser("20% los Jueves con Banco Galicia", ["A"])
    assert p.dias_semana == [3]
    detalle = [{"producto": "A", "subtotal": 1000.0, "ok": True}]
    assert promos_sitio.reintegro_para("Jumbo", [p], detalle, dia=3, dia_hoy=1)[1] == 200.0
    assert promos_sitio.reintegro_para("Jumbo", [p], detalle, dia=1, dia_hoy=1)[1] == 0.0


def test_carrefour_no_descuenta_los_frescos():
    canasta = [{"nombre": "Carne picada", "cantidad": 1, "unidad": "unidad"},
               {"nombre": "Tomate perita lata", "cantidad": 1, "unidad": "unidad"},
               {"nombre": "Fideos", "cantidad": 1, "unidad": "unidad"}]
    precios = {("Carrefour", "Carne picada"): e(10000.0),
               ("Carrefour", "Tomate perita lata"): e(5000.0),
               ("Carrefour", "Fideos"): e(5000.0)}
    promo = [{"nombre": "Carrefour 10%", "banco": "X", "descuento_pct": 10, "tope_reintegro": 0,
              "cadenas_aplica": ["Carrefour"], "dias_semana": [],
              "excluye": main._EXCLUYE_FRESCOS}]
    r = main._analizar(canasta, precios, promo, 1)["Carrefour"]
    # La carne no es base; la lata de tomate sí.
    assert r["total_base"] == 20000.0 and r["reintegro"] == 1000.0, r


def test_la_compra_minima_mira_lo_que_cubre_la_promo():
    canasta = [{"nombre": "Pollo", "cantidad": 1, "unidad": "unidad"},
               {"nombre": "Fideos", "cantidad": 1, "unidad": "unidad"}]
    precios = {("Carrefour", "Pollo"): e(15000.0), ("Carrefour", "Fideos"): e(10000.0)}
    promo = [{"nombre": "Carrefour 15% (mín. $20.000)", "banco": "X", "descuento_pct": 15,
              "tope_reintegro": 0, "compra_minima": 20000.0, "cadenas_aplica": ["Carrefour"],
              "dias_semana": [], "excluye": main._EXCLUYE_FRESCOS}]
    r = main._analizar(canasta, precios, promo, 1)["Carrefour"]
    assert r["reintegro"] == 0.0, r


def test_las_promos_de_carrefour_traen_la_exclusion():
    for p in main.PROMOS_DEFAULT:
        if p.get("cadenas_aplica") == ["Carrefour"] and p.get("descuento_pct", 0) > 0:
            assert p.get("excluye"), p["nombre"]


if __name__ == "__main__":
    import logging
    logging.disable(logging.INFO)
    fallos = 0
    for nombre, fn in sorted(globals().items()):
        if nombre.startswith("test_") and callable(fn):
            try:
                fn(); print(f"  PASS  {nombre}")
            except Exception as ex:
                fallos += 1; print(f"  FAIL  {nombre}: {type(ex).__name__}: {ex}")
    print(f"\n{'TODO OK' if not fallos else str(fallos)+' FALLOS'}")
    raise SystemExit(1 if fallos else 0)
