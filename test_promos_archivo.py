"""
22/12 (6ta vuelta): las promos manuales se leen de data/promos.json. Sin red.

- El archivo del repo es válido: bancos del catálogo, súper conocidos, fechas bien escritas.
- `PROMOS_DEFAULT` sale del archivo con la misma forma que la tabla vieja de main.py
  (MODO con sus bancos y su letra chica, Carrefour con la lista de frescos, días 0-6).
- Las promos con "confirmada": false quedan en el archivo pero no se cargan.
- Un archivo roto da un error que dice qué está mal, y el backend arranca igual sin promos.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests import cache_temporal
cache_temporal.fijar()    # antes de importar main
import main
import promos_archivo

IDS_BANCOS = {b["id"] for b in main.BANCOS_CATALOGO}


def _cargar(ruta=None, **kw):
    return promos_archivo.cargar(
        ruta, bancos_modo=main.BANCOS_MODO, letra_chica_modo=main._LETRA_CHICA_MODO,
        excluye_frescos=main._EXCLUYE_FRESCOS, cadenas_validas=set(main.CADENAS_KEYWORDS),
        bancos_validos=IDS_BANCOS, **kw)


def _archivo(promos):
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    json.dump({"promos": promos}, f, ensure_ascii=False)
    f.close()
    return f.name


def _error(promos) -> str:
    ruta = _archivo(promos)
    try:
        _cargar(ruta)
    except promos_archivo.PromosInvalidas as e:
        return str(e)
    finally:
        os.unlink(ruta)
    raise AssertionError("se esperaba PromosInvalidas")


BASE = {"nombre": "X 10% Lunes Día", "banco": "Naranja X", "descuento_pct": 10,
        "cadenas_aplica": ["Día"], "dias_semana": ["lunes"], "vigente_hasta": "2027-01-31"}


def test_aislado():
    cache_temporal.afirmar_aislado(main)


def test_el_archivo_del_repo_es_valido():
    # Con los bancos del catálogo: main no los valida al arrancar (están definidos después).
    activas = _cargar()
    todas = _cargar(incluir_no_confirmadas=True)
    assert activas and len(todas) >= len(activas)
    assert main.PROMOS_DEFAULT == activas


def test_promos_default_sale_del_archivo():
    assert main.PROMOS_PATH == promos_archivo.RUTA_DEFAULT
    nombres = [p["nombre"] for p in main.PROMOS_DEFAULT]
    assert len(nombres) == len(set(nombres))
    assert "MODO 20% Lunes Chango Más (mín. $75.000)" in nombres


def test_modo_se_expande_como_antes():
    p = next(p for p in main.PROMOS_DEFAULT if p["nombre"].startswith("MODO 20% Lunes Chango Más"))
    assert p["banco"] == "MODO" and p["via"] == "modo"
    assert p["bancos"] == main.BANCOS_MODO
    assert p["medios"] == ["debito", "credito", "prepaga"]
    assert p["letra_chica"] == main._LETRA_CHICA_MODO
    assert p["dias_semana"] == [0]
    assert p["descuento_pct"] == 20.0 and p["tope_reintegro"] == 25000.0
    assert p["compra_minima"] == 75000.0
    assert "modo" not in p and "confirmada" not in p


def test_frescos_y_dias_por_nombre():
    p = next(p for p in main.PROMOS_DEFAULT
             if p["nombre"].startswith("Cuenta DNI 10% Miércoles Carrefour"))
    assert p["excluye"] == main._EXCLUYE_FRESCOS
    assert p["dias_semana"] == [2]
    assert p["medios"] == ["cuenta"]


def test_las_notas_no_se_cargan():
    for p in main.PROMOS_DEFAULT:
        assert not any(k.startswith("_") for k in p), p["nombre"]


def test_las_no_confirmadas_no_se_cargan():
    todas = _cargar(incluir_no_confirmadas=True)
    nombres = {p["nombre"] for p in main.PROMOS_DEFAULT}
    pendientes = [p for p in todas if p["nombre"] not in nombres]
    assert pendientes, "el archivo trae promos de enero sin confirmar"
    ruta = _archivo([dict(BASE, confirmada=False), dict(BASE, nombre="Y 10% Lunes Día")])
    try:
        assert [p["nombre"] for p in _cargar(ruta)] == ["Y 10% Lunes Día"]
    finally:
        os.unlink(ruta)


def test_la_coto_de_modo_sigue_en_enero():
    hoy = "2027-01-12"
    vig = {p["nombre"] for p in main._promos_vigentes(main.PROMOS_DEFAULT, hoy)}
    assert "MODO 25% Martes Coto (productos seleccionados)" in vig


def test_errores_claros():
    assert "vigente_hasta" in _error([dict(BASE, vigente_hasta="31/01/2027")])
    assert "día inválido" in _error([dict(BASE, dias_semana=["lune"])])
    assert "súper desconocidos" in _error([dict(BASE, cadenas_aplica=["Dia"])])
    assert "catálogo de bancos" in _error([dict(BASE, banco="Banco Inventado")])
    assert "campos desconocidos" in _error([dict(BASE, descuento=10)])
    assert "nombre repetido" in _error([BASE, BASE])
    assert "posterior" in _error([dict(BASE, vigente_desde="2027-02-01")])
    msg = _error([dict(BASE, medios=["efectivo"]), dict(BASE, nombre="Z", descuento_pct="10")])
    assert "medios" in msg and "descuento_pct" in msg, msg     # todos los errores juntos


def test_json_mal_escrito():
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    f.write('{"promos": [ {"nombre": "x",} ]}')
    f.close()
    try:
        _cargar(f.name)
        raise AssertionError("se esperaba PromosInvalidas")
    except promos_archivo.PromosInvalidas as e:
        assert "línea" in str(e)
    finally:
        os.unlink(f.name)


def test_archivo_roto_el_backend_arranca_sin_promos():
    ruta = _archivo([dict(BASE, vigente_hasta="mañana")])
    viejo = main.PROMOS_PATH
    try:
        main.PROMOS_PATH = ruta
        assert main._cargar_promos() == []
        main.PROMOS_PATH = "/no/existe/promos.json"
        assert main._cargar_promos() == []
    finally:
        main.PROMOS_PATH = viejo
        os.unlink(ruta)


if __name__ == "__main__":
    import logging
    logging.disable(logging.ERROR)
    fallos = 0
    for nombre, fn in sorted(globals().items()):
        if nombre.startswith("test_") and callable(fn):
            try:
                fn(); print(f"  PASS  {nombre}")
            except Exception as ex:
                fallos += 1; print(f"  FAIL  {nombre}: {type(ex).__name__}: {ex}")
    print(f"\n{'TODO OK' if not fallos else str(fallos)+' FALLOS'}")
    raise SystemExit(1 if fallos else 0)
