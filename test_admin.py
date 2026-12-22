"""
22/12: API cerrada (roadmap T.1). Sin red.

Las rutas que escriben, borran o disparan descargas piden el header X-Admin-Token
igual a la variable ADMIN_TOKEN. Sin ADMIN_TOKEN configurada quedan cerradas (503).
Las rutas de lectura que usa la app siguen abiertas.
"""
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests import cache_temporal
cache_temporal.fijar()    # antes de importar main
import main
from fastapi.testclient import TestClient

CLAVE = "clave-de-prueba-123"
cli = TestClient(main.app)
CADENA = next(iter(main.CADENAS_KEYWORDS))
ITEM = {"cadena": CADENA, "producto": "Prueba admin", "precio_min": 100.0}

RUTAS = [
    ("post", "/refresh", {}),
    ("post", "/api/precargar/1", {}),
    ("post", "/api/precios-manuales", {"json": ITEM}),
    ("delete", "/api/precios-manuales", {"params": {"cadena": CADENA, "producto": "Prueba admin"}}),
    ("get", "/api/diagnostico-zip", {}),
]


def _llamar(metodo, ruta, kw, clave=None):
    headers = {"X-Admin-Token": clave} if clave is not None else {}
    return getattr(cli, metodo)(ruta, headers=headers, **kw)


def test_sin_admin_token_configurado_todo_cerrado():
    with patch.dict(os.environ, {"ADMIN_TOKEN": ""}):
        for metodo, ruta, kw in RUTAS:
            r = _llamar(metodo, ruta, kw, clave="cualquiera")
            assert r.status_code == 503, (ruta, r.status_code)


def test_sin_header_o_con_clave_mala_401():
    with patch.dict(os.environ, {"ADMIN_TOKEN": CLAVE}):
        for metodo, ruta, kw in RUTAS:
            assert _llamar(metodo, ruta, kw).status_code == 401, ruta
            assert _llamar(metodo, ruta, kw, clave="otra").status_code == 401, ruta


def test_con_clave_correcta_carga_y_borra_precio_manual():
    with patch.dict(os.environ, {"ADMIN_TOKEN": CLAVE}):
        r = _llamar("post", "/api/precios-manuales", {"json": ITEM}, clave=CLAVE)
        assert r.status_code == 200, r.text
        lista = cli.get("/api/precios-manuales").json()["precios_manuales"]
        assert "Prueba admin" in lista.get(CADENA, {}), lista
        r = _llamar("delete", "/api/precios-manuales",
                    {"params": {"cadena": CADENA, "producto": "Prueba admin"}}, clave=CLAVE)
        assert r.status_code == 200, r.text


def test_con_clave_correcta_refresh_pasa_el_control():
    with patch.dict(os.environ, {"ADMIN_TOKEN": CLAVE}), \
         patch.object(main, "_bg_descargar", lambda dia: None):
        r = _llamar("post", "/refresh", {}, clave=CLAVE)
        assert r.status_code == 200, r.text


def test_lecturas_de_la_app_siguen_abiertas():
    with patch.dict(os.environ, {"ADMIN_TOKEN": CLAVE}):
        for ruta in ["/api/bancos", "/api/dias", "/api/cadenas", "/api/precios-manuales"]:
            r = cli.get(ruta)
            assert r.status_code not in (401, 503), (ruta, r.status_code)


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
