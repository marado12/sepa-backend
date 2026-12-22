"""
22/12: las promos del sitio respetan los bancos del usuario, y la canasta óptima
se compara contra el mejor súper único con promo. Sin red.

POR QUÉ EXISTE.
1. `comparar` le pasaba a `_analizar` TODAS las promos leídas de los Teasers. Alguien
   sin cuenta en el Nación veía descontado el "20% con Banco Nación" del sitio, y esa
   promo además tapaba la manual de un banco que sí tenía (el sitio le gana a lo manual).
2. La pestaña "óptimo" mostraba el total repartido en varios súper, sin promos, sin
   decir si convenía más comprar todo en uno solo con la promo del usuario.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests import cache_temporal
cache_temporal.fijar()    # antes de importar main
import main
import promos_sitio
from promos_sitio import PromoSitio, filtrar_para_usuario


def _sitio():
    return {
        "Carrefour": [
            PromoSitio(nombre="20% Banco Nación", cadena="Carrefour", descuento_pct=20,
                       banco="Banco Nación", productos=["Leche"]),
            PromoSitio(nombre="10% en tu compra", cadena="Carrefour", descuento_pct=10,
                       banco=None, productos=["Leche"]),
        ],
        "Día": [
            PromoSitio(nombre="25% Macro", cadena="Día", descuento_pct=25,
                       banco="Macro", productos=["Leche"]),
        ],
    }


def test_sin_bancos_solo_quedan_las_promos_sin_banco():
    f = filtrar_para_usuario(_sitio(), set())
    assert [p.nombre for p in f["Carrefour"]] == ["10% en tu compra"], f
    assert "Día" not in f, "una cadena sin promos útiles vuelve al fallback manual"


def test_el_banco_elegido_habilita_su_promo():
    f = filtrar_para_usuario(_sitio(), {"Banco Nación"})
    assert {p.nombre for p in f["Carrefour"]} == {"20% Banco Nación", "10% en tu compra"}


def test_los_nombres_del_sitio_y_de_la_pantalla_coinciden():
    """El sitio dice "Macro" y "Uala"; la pantalla de bancos, "Banco Macro" y "Ualá"."""
    f = filtrar_para_usuario(_sitio(), {"Banco Macro"})
    assert [p.nombre for p in f["Día"]] == ["25% Macro"], f
    assert promos_sitio._clave_banco("Ualá") == promos_sitio._clave_banco("Uala")


def test_la_promo_de_otro_banco_no_tapa_la_manual():
    """Usuario con BBVA: el 25% Macro del sitio no le sirve, así que en Día rige su manual."""
    canasta = [{"nombre": "Leche", "cantidad": 1, "unidad": "unidad"}]
    precios = {("Día", "Leche"): {"precio_min": 1000.0, "precio_por_100u": None}}
    manual = [{"nombre": "BBVA 15% Día", "banco": "BBVA", "descuento_pct": 15,
               "tope_reintegro": 0, "cadenas_aplica": ["Día"], "dias_semana": []}]
    usables = filtrar_para_usuario(_sitio(), {"BBVA"})
    res = main._analizar(canasta, precios, manual, 0, usables)
    assert res["Día"]["mejor_promo"] == "BBVA 15% Día", res["Día"]
    assert res["Día"]["reintegro"] == 150.0
    # Control: sin filtrar, el sitio le ganaba con una promo que el usuario no puede usar.
    res_viejo = main._analizar(canasta, precios, manual, 0, _sitio())
    assert res_viejo["Día"]["mejor_promo"] == "25% Macro"


def _escenario():
    canasta = [{"nombre": "A", "cantidad": 1, "unidad": "unidad"},
               {"nombre": "B", "cantidad": 1, "unidad": "unidad"}]
    e = lambda p: {"precio_min": p, "precio_por_100u": None}
    precios = {("Día", "A"): e(1000.0), ("Día", "B"): e(2000.0),
               ("Coto", "A"): e(1200.0), ("Coto", "B"): e(1500.0)}
    return canasta, precios


def test_dividir_conviene_sin_promos():
    canasta, precios = _escenario()
    res = main._analizar(canasta, precios, [], 0, None)
    opt = main._canasta_optima(canasta, precios)
    c = main._comparar_con_un_solo_super(opt, res)
    # Óptimo: A en Día (1000) + B en Coto (1500) = 2500. Mejor único: Coto 2700.
    assert opt["total_optimo"] == 2500.0
    assert c["cadena"] == "Coto" and c["ahorro_dividiendo"] == 200.0 and c["conviene_dividir"]


def test_con_tu_promo_conviene_un_solo_super():
    canasta, precios = _escenario()
    promo = [{"nombre": "Coto 20%", "banco": "X", "descuento_pct": 20, "tope_reintegro": 0,
              "cadenas_aplica": ["Coto"], "dias_semana": []}]
    res = main._analizar(canasta, precios, promo, 0, None)
    opt = main._canasta_optima(canasta, precios)
    c = main._comparar_con_un_solo_super(opt, res)
    # Coto con 20%: 2700 − 540 = 2160, menos que los 2500 repartidos.
    assert c["cadena"] == "Coto" and c["total_final"] == 2160.0
    assert c["ahorro_dividiendo"] == -340.0 and not c["conviene_dividir"]


def test_un_super_al_que_le_faltan_productos_no_compite():
    canasta, precios = _escenario()
    del precios[("Coto", "B")]
    del precios[("Día", "B")]
    precios[("Vea", "B")] = {"precio_min": 500.0, "precio_por_100u": None}
    res = main._analizar(canasta, precios, [], 0, None)
    opt = main._canasta_optima(canasta, precios)
    assert main._comparar_con_un_solo_super(opt, res) is None



def test_una_promo_vencida_no_se_ofrece():
    """22/12: la tabla manual vence sola. Pasada `vigente_hasta`, la promo desaparece."""
    promos = [{"nombre": "vieja", "vigente_hasta": "2026-11-30"},
              {"nombre": "de hoy", "vigente_hasta": "2026-12-22"},
              {"nombre": "sin fecha"}]
    nombres = [p["nombre"] for p in main._promos_vigentes(promos, hoy="2026-12-22")]
    assert nombres == ["de hoy", "sin fecha"], nombres
    assert all(p.get("vigente_hasta") for p in main.PROMOS_DEFAULT), \
        "toda promo de la tabla manual tiene que tener fecha de vencimiento"


def test_debajo_de_la_compra_minima_no_hay_reintegro():
    canasta = [{"nombre": "A", "cantidad": 1, "unidad": "unidad"}]
    promo = [{"nombre": "Día 20% (mín. 35000)", "banco": "X", "descuento_pct": 20,
              "tope_reintegro": 20000, "compra_minima": 35000,
              "cadenas_aplica": ["Día"], "dias_semana": []}]
    chica = {("Día", "A"): {"precio_min": 30000.0, "precio_por_100u": None}}
    grande = {("Día", "A"): {"precio_min": 40000.0, "precio_por_100u": None}}
    assert main._analizar(canasta, chica, promo, 0, None)["Día"]["reintegro"] == 0.0
    assert main._analizar(canasta, grande, promo, 0, None)["Día"]["reintegro"] == 8000.0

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
