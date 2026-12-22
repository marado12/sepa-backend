"""
22/12: escáner de código de barras. Sin red.

1. /api/producto-por-ean devuelve el nombre del producto con ese EAN (lo que se repite
   entre cadenas), 400 si el código no tiene forma de EAN y 404 si nadie lo tiene.
2. `buscar_precios_online`: si el ítem trae `ean`, el candidato con ese mismo EAN es el
   producto exacto y le gana a otro con mejor nombre. Sin `ean`, nada cambia.
"""
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests import cache_temporal
cache_temporal.fijar()    # antes de importar main
import main
from fuentes import Oferta, Resultado
from precios_vtex import buscar_precios_online
from fastapi.testclient import TestClient

EAN = "7790070012345"


def _of(cadena, producto, precio, ean=None):
    return Oferta(cadena=cadena, producto=producto, precio=precio, precio_lista=None,
                  origen="vtex", ean=ean, marca="Marca")


class _Fuente:
    def __init__(self, ofertas): self.ofertas = ofertas
    def buscar(self, query, cadenas=None):
        return Resultado(consultadas=list(cadenas or []),
                         ofertas=[o for o in self.ofertas if o.cadena in (cadenas or [])])


def test_el_endpoint_devuelve_el_nombre_mas_repetido():
    res = Resultado(consultadas=["Día", "Vea", "Carrefour"], ofertas=[
        _of("Día", "Yerba Mate Playadito 1 Kg", 5000, EAN),
        _of("Vea", "Yerba Mate Playadito 1 Kg", 5200, EAN),
        _of("Carrefour", "Yerba mate Playadito suave 1 kg.", 5100, EAN),
    ])
    with patch.object(main.FuenteVTEX, "buscar_ean", return_value=res):
        r = TestClient(main.app).get(f"/api/producto-por-ean?ean={EAN}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["nombre"] == "Yerba Mate Playadito 1 Kg"
    assert d["cadenas"] == ["Carrefour", "Día", "Vea"]
    # 22/12: precio de cada súper, del más barato al más caro
    assert [(p["cadena"], p["precio"]) for p in d["precios"]] == [
        ("Día", 5000), ("Carrefour", 5100), ("Vea", 5200)], d["precios"]


def test_precios_uno_por_cadena_y_sin_los_no_disponibles():
    agotado = _of("Vea", "Yerba Mate Playadito 1 Kg", 4000, EAN)
    agotado.disponible = False
    res = Resultado(consultadas=["Día", "Vea"], ofertas=[
        _of("Día", "Yerba Mate Playadito 1 Kg", 5300, EAN),
        _of("Día", "Yerba Mate Playadito 1 Kg x2", 5000, EAN),
        agotado,
    ])
    with patch.object(main.FuenteVTEX, "buscar_ean", return_value=res):
        d = TestClient(main.app).get(f"/api/producto-por-ean?ean={EAN}").json()
    assert [(p["cadena"], p["precio"]) for p in d["precios"]] == [("Día", 5000)], d["precios"]


def test_codigo_invalido_y_no_encontrado():
    c = TestClient(main.app)
    assert c.get("/api/producto-por-ean?ean=abc").status_code == 400
    assert c.get("/api/producto-por-ean?ean=123").status_code == 400
    with patch.object(main.FuenteVTEX, "buscar_ean", return_value=Resultado(consultadas=["Día"])):
        assert c.get(f"/api/producto-por-ean?ean={EAN}").status_code == 404


def test_el_mismo_ean_gana_al_mejor_nombre():
    item = {"nombre": "Yerba mate", "cantidad": 1, "unidad": "unidad", "ean": EAN}
    fuente = _Fuente([
        _of("Día", "Yerba mate", 3000, "7790000000001"),           # nombre exacto, otro producto
        _of("Día", "Playadito suave 1 kg", 5000, EAN),             # el escaneado
    ])
    precios, _ = buscar_precios_online([item], ["Día"], fuente, main.normalizar)
    assert precios[("Día", "Yerba mate")]["ean"] == EAN, precios


def test_sin_ean_en_el_item_no_cambia_nada():
    item = {"nombre": "Yerba mate", "cantidad": 1, "unidad": "unidad"}
    fuente = _Fuente([
        _of("Día", "Yerba mate", 3000, "7790000000001"),
        _of("Día", "Playadito suave 1 kg", 5000, EAN),
    ])
    precios, _ = buscar_precios_online([item], ["Día"], fuente, main.normalizar)
    assert precios[("Día", "Yerba mate")]["ean"] == "7790000000001", precios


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
