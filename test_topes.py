"""
22/12: topes de las rutas abiertas (limites.py). Sin red.

- /api/comparar: hasta 50 productos, radio entre 0,5 y 20 km, 20 pedidos por minuto por IP.
- Sugerencias y escáner también tienen su límite por minuto.
- Caché de 10 minutos por búsqueda en las tiendas; un resultado con cadenas caídas no se guarda.
- CORS: solo la app, sus vistas previas de Vercel y localhost.
"""
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests import cache_temporal
cache_temporal.fijar()    # antes de importar main
import main
import limites
from fastapi import HTTPException
from fastapi.testclient import TestClient
from fuentes import Oferta, Resultado

cli = TestClient(main.app)
JUNIN = {"lat": -34.58731, "lon": -60.93391}


class FuenteContadora:
    nombre = "contadora"
    def __init__(self, caidas=None):
        self.llamadas = 0
        self.caidas = caidas or {}
    def cadenas_soportadas(self):
        return ["Carrefour", "Día"]
    def buscar(self, query, cadenas=None):
        self.llamadas += 1
        cs = list(cadenas or self.cadenas_soportadas())
        return Resultado(ofertas=[Oferta(cadena=c, producto="Leche entera 1 L", precio=1000.0,
                                         precio_lista=1000.0, origen="vtex") for c in cs],
                         fallidas=dict(self.caidas), consultadas=cs)


def _comparar(**extra):
    cuerpo = {**JUNIN, "canasta": [{"nombre": "leche"}], **extra}
    return cli.post("/api/comparar", json=cuerpo)


def test_lista_de_mas_de_50_productos_rechazada():
    limites.LIMITE_COMPARAR.reiniciar()
    r = _comparar(canasta=[{"nombre": f"producto {i}"} for i in range(51)])
    assert r.status_code == 400, r.status_code
    assert "50" in r.json()["detail"]


def test_nombre_demasiado_largo_rechazado():
    limites.LIMITE_COMPARAR.reiniciar()
    r = _comparar(canasta=[{"nombre": "x" * 201}])
    assert r.status_code == 400, r.status_code


def test_radio_acotado_a_20_km():
    limites.LIMITE_COMPARAR.reiniciar()
    vistos = []
    def falsa(req, dia, canasta):
        vistos.append(req.radio_km)
        return {}, {"origen_precios": "online"}
    async def falsa_async(req, dia, canasta):
        return falsa(req, dia, canasta)
    with patch.object(main, "_resolver_precios", falsa_async):
        _comparar(radio_km=5000)
        _comparar(radio_km=-3)
        _comparar(radio_km=3)
    assert vistos == [20.0, 0.5, 3.0], vistos


def test_mas_de_20_comparaciones_por_minuto_429():
    limites.LIMITE_COMPARAR.reiniciar()
    async def vacio(req, dia, canasta):
        return {}, {"origen_precios": "online"}
    with patch.object(main, "_resolver_precios", vacio):
        codigos = [_comparar().status_code for _ in range(21)]
    assert 429 not in codigos[:20], codigos
    assert codigos[20] == 429, codigos
    # Otra IP no queda bloqueada por la primera.
    limites.LIMITE_COMPARAR.registrar("10.0.0.2")
    limites.LIMITE_COMPARAR.reiniciar()


def test_la_ventana_se_libera_despues_de_un_minuto():
    lim = limites.LimitePorMinuto("prueba", por_ip=2, global_=100)
    lim.registrar("1.1.1.1", ahora=0)
    lim.registrar("1.1.1.1", ahora=1)
    try:
        lim.registrar("1.1.1.1", ahora=2)
        raise AssertionError("debía cortar")
    except HTTPException as e:
        assert e.status_code == 429
    lim.registrar("1.1.1.1", ahora=61)   # el primero ya salió de la ventana


def test_limite_global_entre_todas_las_ips():
    lim = limites.LimitePorMinuto("prueba", por_ip=100, global_=3)
    for i in range(3):
        lim.registrar(f"2.2.2.{i}", ahora=0)
    try:
        lim.registrar("2.2.2.99", ahora=1)
        raise AssertionError("debía cortar")
    except HTTPException as e:
        assert e.status_code == 503


def test_ip_sale_de_x_forwarded_for():
    class Req:
        headers = {"x-forwarded-for": "190.1.2.3, 10.0.0.1"}
        client = None
    assert limites.ip_cliente(Req()) == "190.1.2.3"


def test_sugerencias_y_escaner_tienen_limite():
    limites.LIMITE_EAN.reiniciar()
    with patch.object(limites.LIMITE_EAN, "por_ip", 1):
        cli.get("/api/producto-por-ean", params={"ean": "abc"})        # 400, pero cuenta
        assert cli.get("/api/producto-por-ean", params={"ean": "abc"}).status_code == 429
    limites.LIMITE_EAN.reiniciar()
    limites.LIMITE_SUGERENCIAS.reiniciar()
    with patch.object(limites.LIMITE_SUGERENCIAS, "por_ip", 1):
        cli.get("/api/buscar-productos", params={"q": ""})
        assert cli.get("/api/buscar-productos", params={"q": ""}).status_code == 429
    limites.LIMITE_SUGERENCIAS.reiniciar()


def test_cache_evita_repetir_la_busqueda():
    f = FuenteContadora()
    c = limites.FuenteConCache(f)
    c.buscar("Leche  entera", ["Día", "Carrefour"])
    c.buscar("leche entera", ["Carrefour", "Día"])
    assert f.llamadas == 1, f.llamadas
    c.buscar("leche entera", ["Carrefour"])           # otras cadenas: otra búsqueda
    assert f.llamadas == 2, f.llamadas


def test_cache_vence():
    f = FuenteContadora()
    c = limites.FuenteConCache(f, ttl_s=0)
    c.buscar("leche", ["Día"]); c.buscar("leche", ["Día"])
    assert f.llamadas == 2, f.llamadas


def test_cache_no_guarda_resultados_con_cadenas_caidas():
    f = FuenteContadora(caidas={"Día": "timeout"})
    c = limites.FuenteConCache(f)
    c.buscar("leche", ["Día"]); c.buscar("leche", ["Día"])
    assert f.llamadas == 2, f.llamadas


def test_fuente_online_usa_cache():
    main._fuente_online = None
    assert isinstance(main._get_fuente_online(), limites.FuenteConCache)
    main._fuente_online = None


def test_cors_solo_la_app():
    def origen(o):
        return cli.options("/api/comparar", headers={
            "Origin": o, "Access-Control-Request-Method": "POST"}).headers.get("access-control-allow-origin")
    assert origen("https://superahorro.vercel.app") == "https://superahorro.vercel.app"
    assert origen("http://localhost:5173") == "http://localhost:5173"
    assert origen("https://superahorro-git-rama-marado12.vercel.app") is not None
    assert origen("https://copia-mala.vercel.app") is None
    assert origen("https://evil.example.com") is None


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
