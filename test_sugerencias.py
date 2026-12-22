"""
22/12: sugerencias de la canasta desde los precios online. Sin red.

1. Si el SEPA no está cargado (lo normal en Render), /api/buscar-productos sugiere
   productos de las tiendas online, agrupados por nombre, con el precio más bajo y
   en cuántos súper está.
2. Primero los que tienen todas las palabras escritas; después los que están en más súper.
3. Un texto corto no consulta nada; un error de la fuente devuelve lista vacía.
4. La misma búsqueda no vuelve a consultar las tiendas (caché en memoria).
5. Con FUENTE_PRECIOS=sepa no se consulta la fuente online.
6. (segunda vuelta) Cada súper va por separado: lo que llega antes de SUGERENCIAS_ESPERA_S
   sale ya, con `completo: false`; el súper lento completa el caché en segundo plano.
7. Cada sugerencia trae la foto y el precio en cada súper, del más barato al más caro.
"""
import time
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests import cache_temporal
cache_temporal.fijar()    # antes de importar main
import main
from fuentes import Oferta, Resultado
from fastapi.testclient import TestClient


def _of(cadena, producto, precio, marca="Marca", ean=None, disponible=True, imagen=None):
    return Oferta(cadena=cadena, producto=producto, precio=precio, precio_lista=None,
                  origen="vtex", ean=ean, marca=marca, disponible=disponible, imagen=imagen)


class _Fuente:
    def __init__(self, ofertas=None, falla=False):
        self.ofertas = ofertas or []
        self.falla = falla
        self.llamadas = 0

    def buscar(self, query, cadenas=None):
        self.llamadas += 1
        if self.falla:
            raise RuntimeError("sin red")
        return Resultado(consultadas=["Día", "Vea", "Coto"], ofertas=list(self.ofertas))


LECHES = [
    _of("Día", "Leche Entera La Serenísima 1 L", 1500, "La Serenísima", "7790742000011",
        imagen="https://dia.example/leche.jpg"),
    _of("Vea", "Leche entera La Serenísima 1 l", 1450, "La Serenísima"),
    _of("Coto", "Leche Entera La Serenísima 1 L", 1490, "La Serenísima"),
    _of("Día", "Leche Descremada Día 1 L", 1100, "Día"),
    _of("Vea", "Dulce de Leche Vea 400 g", 2000, "Vea"),
    _of("Coto", "Leche Entera Sin Stock 1 L", 900, "X", disponible=False),
]


def _limpiar():
    main._cache_sugerencias.clear()
    main._sugerencias_en_curso.clear()


def _pedir(q, fuente):
    _limpiar()
    with patch.object(main, "_fuente_sugerencias", fuente), \
         patch.object(main, "_cache", {}):
        return TestClient(main.app).get("/api/buscar-productos", params={"q": q, "limite": 8})


def test_sin_sepa_sugiere_desde_online_agrupado():
    r = _pedir("leche entera", _Fuente(LECHES))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["fuente"] == "online"
    primera = d["sugerencias"][0]
    assert primera["variantes"] == 3, primera
    assert primera["cadenas"] == ["Coto", "Día", "Vea"]
    assert primera["precio_desde"] == 1450 and primera["cadena_mas_barata"] == "Vea"
    assert primera["marca"] == "La Serenísima"
    assert primera["imagen"] == "https://dia.example/leche.jpg"
    assert list(primera["precios"].items()) == [("Vea", 1450), ("Coto", 1490), ("Día", 1500)]
    assert d["completo"] is True
    assert primera["ean"] == "7790742000011"
    nombres = [s["nombre"] for s in d["sugerencias"]]
    assert "Leche Entera Sin Stock 1 L" not in nombres, "lo que no hay en stock no se sugiere"


def test_primero_las_que_tienen_todas_las_palabras():
    d = _pedir("leche entera", _Fuente(LECHES)).json()
    nombres = [s["nombre"] for s in d["sugerencias"]]
    # "Descremada" y "Dulce de leche" no dicen "entera": van después
    assert nombres.index("Leche Descremada Día 1 L") > 0
    assert nombres.index("Dulce de Leche Vea 400 g") > 0


def test_texto_corto_no_consulta_y_un_error_da_vacio():
    f = _Fuente(LECHES)
    assert _pedir("le", f).json()["sugerencias"] == []
    assert f.llamadas == 0
    assert _pedir("leche", _Fuente(falla=True)).json()["sugerencias"] == []


def test_la_misma_busqueda_usa_el_cache():
    f = _Fuente(LECHES)
    _limpiar()
    with patch.object(main, "_fuente_sugerencias", f), patch.object(main, "_cache", {}):
        c = TestClient(main.app)
        a = c.get("/api/buscar-productos", params={"q": "Leche"}).json()
        b = c.get("/api/buscar-productos", params={"q": "leche "}).json()
    assert f.llamadas == 1, f.llamadas
    assert a["sugerencias"] == b["sugerencias"]


def test_un_fallo_de_red_no_queda_en_cache():
    class _Caida(_Fuente):
        def buscar(self, query, cadenas=None):
            self.llamadas += 1
            return Resultado(consultadas=["Día"], fallidas={"Día": "Timeout"})
    f = _Caida()
    _limpiar()
    with patch.object(main, "_fuente_sugerencias", f), patch.object(main, "_cache", {}):
        c = TestClient(main.app)
        c.get("/api/buscar-productos", params={"q": "leche"})
        c.get("/api/buscar-productos", params={"q": "leche"})
    assert f.llamadas == 2, f.llamadas


def test_modo_sepa_no_consulta_online():
    f = _Fuente(LECHES)
    with patch.object(main, "FUENTE_PRECIOS", "sepa"):
        d = _pedir("leche", f).json()
    assert d == {"sugerencias": [], "fuente": "sepa", "completo": True}
    assert f.llamadas == 0


def test_vtex_y_coto_traen_la_foto():
    from fuentes import FuenteVTEX, FuenteCoto
    prod = {"productName": "Leche Entera 1 L", "brand": "X", "items": [{
        "ean": "7790000000001", "measurementUnit": "un", "unitMultiplier": 1,
        "images": [{"imageUrl": "https://vea.example/arquivos/leche.jpg"}],
        "sellers": [{"commertialOffer": {"Price": 1500, "IsAvailable": True,
                                          "AvailableQuantity": 10}}]}]}
    of = FuenteVTEX._a_oferta("Vea", prod)
    assert of is not None and of.imagen == "https://vea.example/arquivos/leche.jpg", of
    prod["items"][0]["images"] = []
    assert FuenteVTEX._a_oferta("Vea", prod).imagen is None
    attrs = {"product.description": ["Leche Entera 1 L"], "sku.activePrice": ["1500"],
             "product.mediumImage.url": ["https://static.coto.example/medium/1.jpg"]}
    ofs = FuenteCoto._parsear({"records": [{"records": [{"attributes": attrs}]}]})
    assert ofs and ofs[0].imagen == "https://static.coto.example/medium/1.jpg", ofs


class _Sub:
    """Una fuente con varias cadenas, como FuenteVTEX; `lentas` tardan en contestar."""
    def __init__(self, ofertas, lentas=(), demora=0.6):
        self.ofertas, self.lentas, self.demora = ofertas, set(lentas), demora
        self.nombre = "sub"
    def cadenas_soportadas(self):
        return sorted({o.cadena for o in self.ofertas})
    def buscar(self, query, cadenas=None):
        if cadenas and set(cadenas) & self.lentas:
            time.sleep(self.demora)
        return Resultado(consultadas=list(cadenas or []),
                         ofertas=[o for o in self.ofertas if not cadenas or o.cadena in cadenas])


class _Compuesta:
    def __init__(self, *fuentes): self.fuentes = list(fuentes)


def test_el_super_lento_no_frena_la_respuesta():
    fuente = _Compuesta(_Sub(LECHES, lentas={"Coto"}))
    _limpiar()
    with patch.object(main, "_fuente_sugerencias", fuente), patch.object(main, "_cache", {}), \
         patch.object(main, "SUGERENCIAS_ESPERA_S", 0.2):
        c = TestClient(main.app)
        t0 = time.monotonic()
        d = c.get("/api/buscar-productos", params={"q": "leche entera"}).json()
        assert time.monotonic() - t0 < 0.5, "esperó al súper lento"
        assert d["completo"] is False
        assert d["sugerencias"][0]["cadenas"] == ["Día", "Vea"], d["sugerencias"][0]
        time.sleep(0.8)        # Coto termina en segundo plano y completa el caché
        d2 = c.get("/api/buscar-productos", params={"q": "leche entera"}).json()
    assert d2["completo"] is True
    assert d2["sugerencias"][0]["cadenas"] == ["Coto", "Día", "Vea"], d2["sugerencias"][0]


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
