"""
22/12: con qué paga el usuario (débito, crédito, dinero en cuenta, marca) y las promos de
MODO para cualquier banco adherido. Sin red.

POR QUÉ EXISTE.
1. Las promos de MODO estaban cargadas como "BNA 20% ...": alguien con Galicia no las
   veía, y alguien con Nación solo si marcaba crédito (valen también con débito).
2. Cuenta DNI en Carrefour vale con la app y no con la Visa débito; Mercado Pago, con
   dinero en cuenta. Sin medio ni marca la app prometía descuentos que en la caja no salen.
3. La de Coto con MODO es solo en productos seleccionados: descontarla del total inflaba
   el ahorro.

Los tests de medios_pago.py corren solo con stdlib. Los que usan `main` necesitan las
dependencias del proyecto (corren en CI).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import medios_pago as mp

MODO = {"nombre": "MODO 20% Día", "banco": "MODO", "bancos": ["Banco Nación", "Banco Galicia"],
        "via": "modo", "medios": ["debito", "credito", "prepaga"], "descuento_pct": 20}
CUENTA_DNI = {"nombre": "Cuenta DNI 10% Carrefour", "banco": "Banco Provincia", "via": "app",
              "medios": ["cuenta"], "descuento_pct": 10}
VISA_NFC = {"nombre": "Cuenta DNI 20% Coto Visa", "banco": "Banco Provincia", "via": "app",
            "medios": ["debito"], "marcas": ["visa"], "descuento_pct": 20}
VIEJA = {"nombre": "BNA crédito", "banco": "Banco Nación", "medio": "credito", "descuento_pct": 30}


def test_modo_vale_para_cualquier_banco_adherido_con_debito():
    galicia_debito = [{"banco_id": "Banco Galicia", "medios": ["debito"]}]
    assert mp.banco_que_la_usa(MODO, galicia_debito) == "Banco Galicia"


def test_modo_no_vale_con_dinero_en_cuenta_ni_con_un_banco_no_adherido():
    assert mp.banco_que_la_usa(MODO, [{"banco_id": "Banco Galicia", "medios": ["cuenta"]}]) is None
    assert mp.banco_que_la_usa(MODO, [{"banco_id": "Banco Provincia", "medios": ["debito"]}]) is None


def test_quien_no_usa_modo_no_ve_sus_promos():
    b = [{"banco_id": "Banco Nación", "medios": ["debito"], "usa_modo": False}]
    assert mp.banco_que_la_usa(MODO, b) is None


def test_cuenta_dni_en_carrefour_pide_dinero_en_cuenta():
    solo_tarjeta = [{"banco_id": "Banco Provincia",
                     "tarjetas": [{"tipo": "debito", "marca": "visa"}]}]
    assert mp.banco_que_la_usa(CUENTA_DNI, solo_tarjeta) is None
    con_app = [{"banco_id": "Banco Provincia", "medios": ["cuenta"]}]
    assert mp.banco_que_la_usa(CUENTA_DNI, con_app) == "Banco Provincia"


def test_billetera_del_formato_viejo_es_dinero_en_cuenta():
    viejo = [{"banco_id": "Banco Provincia", "medios": ["billetera"]}]
    assert mp.banco_que_la_usa(CUENTA_DNI, viejo) == "Banco Provincia"


def test_la_marca_cuenta_si_el_usuario_la_dijo():
    master = [{"banco_id": "Banco Provincia", "tarjetas": [{"tipo": "debito", "marca": "mastercard"}]}]
    visa = [{"banco_id": "Banco Provincia", "tarjetas": [{"tipo": "debito", "marca": "visa"}]}]
    sin_marca = [{"banco_id": "Banco Provincia", "tarjetas": [{"tipo": "debito"}]}]
    assert mp.banco_que_la_usa(VISA_NFC, master) is None
    assert mp.banco_que_la_usa(VISA_NFC, visa) == "Banco Provincia"
    assert mp.banco_que_la_usa(VISA_NFC, sin_marca) == "Banco Provincia", \
        "sin marca no se descarta: el front avisa que la verifique"


def test_dos_tarjetas_del_mismo_tipo_en_un_banco():
    """22/12 (4ta vuelta): una Visa y una Mastercard de crédito del mismo banco.
    Una promo solo Visa le sirve aunque la otra tarjeta sea Mastercard."""
    credito_visa = {**VISA_NFC, "medios": ["credito"]}
    dos = [{"banco_id": "Banco Provincia", "medios": ["credito"],
            "tarjetas": [{"tipo": "credito", "marca": "mastercard"},
                         {"tipo": "credito", "marca": "visa"}]}]
    solo_master = [{"banco_id": "Banco Provincia", "medios": ["credito"],
                    "tarjetas": [{"tipo": "credito", "marca": "mastercard"}]}]
    assert mp.banco_que_la_usa(credito_visa, dos) == "Banco Provincia"
    assert mp.banco_que_la_usa(credito_visa, solo_master) is None


def test_las_promos_y_los_bancos_del_formato_viejo_siguen_andando():
    assert mp.banco_que_la_usa(VIEJA, [{"banco_id": "Banco Nación", "medios": ["credito"]}])
    assert not mp.banco_que_la_usa(VIEJA, [{"banco_id": "Banco Nación", "medios": ["debito"]}])
    assert mp.banco_que_la_usa(VIEJA, [{"banco_id": "Banco Nación", "medios": []}]), \
        "un banco guardado sin medios no restringe, como antes"


def test_filtrar_dice_con_que_banco_paga():
    b = [{"banco_id": "Banco Provincia", "medios": ["cuenta"]},
         {"banco_id": "Banco Galicia", "medios": ["credito"]}]
    res = {p["nombre"]: p["banco_usuario"] for p in mp.filtrar_promos([MODO, CUENTA_DNI, VIEJA], b)}
    assert res == {"MODO 20% Día": "Banco Galicia", "Cuenta DNI 10% Carrefour": "Banco Provincia"}


def test_promos_del_banco_incluye_las_de_modo():
    nombres = [p["nombre"] for p in mp.promos_del_banco([MODO, CUENTA_DNI, VIEJA], "Banco Nación")]
    assert nombres == ["MODO 20% Día", "BNA crédito"]


# ── Con main (CI): test_main_* ────────────────────────────────────────────────────────────

def _main():
    from tests import cache_temporal
    cache_temporal.fijar()
    import main
    return main


def test_main_tabla_coherente():
    main = _main()
    ids = {b["id"] for b in main.BANCOS_CATALOGO}
    for p in main.PROMOS_DEFAULT:
        assert p.get("vigente_hasta"), p["nombre"]
        for m in mp.medios_de(p):
            assert m in mp.MEDIOS, (p["nombre"], m)
        for m in p.get("marcas", []):
            assert m in mp.MARCAS, (p["nombre"], m)
        if p.get("via") != "modo" or p.get("banco") != "MODO":
            assert p["banco"] in ids, f"{p['nombre']}: el banco no está en el catálogo"
    for b in main.BANCOS_CATALOGO:
        for m in b["medios"]:
            assert m in mp.MEDIOS, (b["id"], m)
    assert "Banco Provincia" not in main.BANCOS_MODO


def test_main_hipotecario_y_comafi_tienen_las_de_modo():
    # 22/12 (5ta vuelta): estaban en BANCOS_MODO pero no en el catálogo, así que nadie
    # podía elegirlos. Al sumarlos, ven las promos de MODO.
    main = _main()
    ids = {b["id"] for b in main.BANCOS_CATALOGO}
    for bid in ("Banco Hipotecario", "Banco Comafi"):
        assert bid in ids and bid in main.BANCOS_MODO, bid
        modo = [p for p in mp.promos_del_banco(main.PROMOS_DEFAULT, bid) if p.get("via") == "modo"]
        assert modo, bid
    assert {"Tarjeta Cencosud", "Brubank"} <= ids


def test_main_coto_modo_no_se_descuenta_del_total():
    main = _main()
    coto = next(p for p in main.PROMOS_DEFAULT if p["cadenas_aplica"] == ["Coto"]
                and p.get("via") == "modo")
    canasta = [{"nombre": "A", "cantidad": 1, "unidad": "unidad"}]
    precios = {("Coto", "A"): {"precio_min": 50000.0, "precio_por_100u": None}}
    res = main._analizar(canasta, precios, [coto], 1, None)
    assert res["Coto"]["reintegro"] == 0.0, res["Coto"]


def test_main_galicia_con_debito_ve_el_20_de_dia_los_viernes():
    main = _main()
    promos = mp.filtrar_promos(main._promos_vigentes(main.PROMOS_DEFAULT, "2026-12-22"),
                               [{"banco_id": "Banco Galicia", "medios": ["debito"]}])
    canasta = [{"nombre": "A", "cantidad": 1, "unidad": "unidad"}]
    precios = {("Día", "A"): {"precio_min": 50000.0, "precio_por_100u": None}}
    res = main._analizar(canasta, precios, promos, 4, None)
    assert res["Día"]["reintegro"] == 10000.0, res["Día"]


def test_main_una_promo_que_todavia_no_empezo_no_cuenta():
    main = _main()
    p = [{"nombre": "sáb 26", "vigente_desde": "2026-12-26", "vigente_hasta": "2026-12-26"}]
    assert main._promos_vigentes(p, "2026-12-22") == []
    assert main._promos_vigentes(p, "2026-12-26") == p
    assert main._promos_vigentes(p, "2026-12-27") == []


if __name__ == "__main__":
    import logging
    logging.disable(logging.INFO)
    solo_stdlib = "--solo-stdlib" in sys.argv
    fallos = 0
    for nombre, fn in list(globals().items()):
        if nombre.startswith("test_") and callable(fn):
            if solo_stdlib and nombre.startswith("test_main_"):
                print(f"  SKIP  {nombre}"); continue
            try:
                fn(); print(f"  PASS  {nombre}")
            except Exception as e:
                fallos += 1; print(f"  FAIL  {nombre}: {type(e).__name__}: {e}")
    print(f"\n{'TODO OK' if not fallos else str(fallos)+' FALLOS'}")
    raise SystemExit(1 if fallos else 0)
