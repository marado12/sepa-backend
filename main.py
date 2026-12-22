"""
Backend FastAPI — Comparador de Supermercados SEPA
Deploy: Railway / Render / Fly.io
"""

import gc
import io, os, re, math, time, zipfile, logging, json
import secrets
from datetime import datetime, timedelta, timezone
from itertools import combinations
from typing import Optional
from contextlib import asynccontextmanager

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pandas as pd
import requests
from fastapi import FastAPI, HTTPException, BackgroundTasks, Query, Header, Depends
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from outliers import detect_outliers, outlier_summary, load_all_chains, PARQUET_DIR

import sucursales
from fuentes import FuenteCompuesta, FuenteCoto, FuenteVTEX, Resultado
from precios_vtex import _pedido, _pide_contenido, buscar_precios_online, precio_unitario
import promos_sitio
import medios_pago
import limites

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)



# ─────────────────────────────────────────────
#  CONFIGURACIÓN
# ─────────────────────────────────────────────

CACHE_DIR = os.environ.get("CACHE_DIR", "/tmp/sepa_cache")
os.makedirs(CACHE_DIR, exist_ok=True)

# Precios manuales: complementan el SEPA cuando una cadena no reporta un producto.
# Formato del archivo JSON:
# {
#   "Día": {
#     "Pollo entero":  { "precio_min": 4500.0, "nota": "precio por kg, actualizado 2024-05-01" },
#     "Jabón polvo":   { "precio_min": 1200.0, "nota": "Ariel 1kg" }
#   },
#   "Vea": {
#     "Carne picada":  { "precio_min": 3800.0, "nota": "precio por kg" }
#   }
# }
PRECIOS_MANUALES_PATH = os.environ.get(
    "PRECIOS_MANUALES_PATH", os.path.join(CACHE_DIR, "precios_manuales.json")
)


def _leer_precios_manuales() -> dict:
    """Lee el JSON de precios manuales. Devuelve {} si no existe o está corrupto."""
    try:
        with open(PRECIOS_MANUALES_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.warning(f"Error leyendo precios_manuales.json: {e}")
        return {}


def _guardar_precios_manuales(data: dict) -> None:
    with open(PRECIOS_MANUALES_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ── Selección de fuente de precios ────────────────────────────────
# El 09/09/2026 el SEPA se cayó (ICMP responde, TCP :443 no, desde Argentina,
# Render y Azure) y la app quedó inutilizable por depender de un solo origen.
#
#   "sepa"   → solo SEPA. Comportamiento idéntico al de antes de este cambio.
#   "online" → solo tiendas online (VTEX + Coto). Trae la oferta web y las
#              promos bancarias, pero no distingue entre sucursales.
#   "auto"   → SEPA si tiene datos; si falla o no encuentra nada, online.
FUENTE_PRECIOS = os.environ.get("FUENTE_PRECIOS", "auto").strip().lower()

# Jumbo y Disco NO están en data/sucursales.csv: el SEPA no los reportaba en el
# snapshot del que salió el catálogo. Sus APIs online sí responden.
# Por defecto NO se consultan: recomendar un Jumbo a 200 km rompe la promesa del
# producto ("la compra óptima cerca tuyo"), que es peor que no ofrecerlo. Se
# reportan aparte en la respuesta para que la ausencia sea visible y no silenciosa.
INCLUIR_CADENAS_SIN_GEO = os.environ.get("INCLUIR_CADENAS_SIN_GEO", "0") == "1"

SEPA_URLS = {
    0: "https://datos.produccion.gob.ar/dataset/6f47ec76-d1ce-4e34-a7e1-621fe9b1d0b5/resource/0a9069a9-06e8-4f98-874d-da5578693290/download/sepa_lunes.zip",
    1: "https://datos.produccion.gob.ar/dataset/6f47ec76-d1ce-4e34-a7e1-621fe9b1d0b5/resource/9dc06241-cc83-44f4-8e25-c9b1636b8bc8/download/sepa_martes.zip",
    2: "https://datos.produccion.gob.ar/dataset/6f47ec76-d1ce-4e34-a7e1-621fe9b1d0b5/resource/1e92cd42-4f94-4071-a165-62c4cb2ce23c/download/sepa_miercoles.zip",
    3: "https://datos.produccion.gob.ar/dataset/6f47ec76-d1ce-4e34-a7e1-621fe9b1d0b5/resource/d076720f-a7f0-4af8-b1d6-1b99d5a90c14/download/sepa_jueves.zip",
    4: "https://datos.produccion.gob.ar/dataset/6f47ec76-d1ce-4e34-a7e1-621fe9b1d0b5/resource/91bc072a-4726-44a1-85ec-4a8467aad27e/download/sepa_viernes.zip",
    5: "https://datos.produccion.gob.ar/dataset/6f47ec76-d1ce-4e34-a7e1-621fe9b1d0b5/resource/b3c3da5d-213d-41e7-8d74-f23fda0a3c30/download/sepa_sabado.zip",
    6: "https://datos.produccion.gob.ar/dataset/6f47ec76-d1ce-4e34-a7e1-621fe9b1d0b5/resource/f8e75128-515a-436e-bf8d-5c63a62f2005/download/sepa_domingo.zip",
}

# Keywords para razon_social (primer intento)
CADENAS_KEYWORDS = {
    "Jumbo":      ["Cencosud", "CENCOSUD"],
    "Disco":      ["Cencosud", "CENCOSUD"],
    "Vea":        ["Cencosud", "CENCOSUD"],
    "Coto":       ["COTO CENTRO INTEGRAL", "COTO CICSA"],
    "Día":        ["DIA Argentina", "Supermercados DIA"],
    "Carrefour":  ["DORINKA"],
    "Chango Más": ["INC S.A", "INC SA", "SuperChangomas", "Changomas"],
}

# Keywords para comercio_bandera_nombre — resuelve ambigüedades que la razon social no puede.
# Cencosud opera Jumbo, Disco y Vea con la MISMA razon social → hay que mirar la bandera.
# DORINKA opera Carrefour Y Chango Más → idem.
CADENAS_BANDERA_KEYWORDS = {
    "Jumbo":      ["Jumbo"],
    "Disco":      ["Disco"],
    "Vea":        ["Vea"],
    "Coto":       ["Coto"],
    "Día":        ["DIA", "Dia"],
    "Carrefour":  ["Carrefour"],
    "Chango Más": ["ChangoMas", "Changomas", "Chango Mas", "SuperChangomas"],
}

CANASTA_DEFAULT = [
    {"nombre": "Leche entera",     "cantidad": 4, "unidad": "litro",  "categoria": "Lácteos",    "palabras_clave": ["leche entera"]},
    {"nombre": "Pan lactal",       "cantidad": 2, "unidad": "unidad", "categoria": "Panadería",  "palabras_clave": ["pan lactal"]},
    {"nombre": "Arroz largo fino", "cantidad": 2, "unidad": "kg",     "categoria": "Secos",      "palabras_clave": ["arroz largo fino"]},
    {"nombre": "Fideos spaghetti", "cantidad": 2, "unidad": "kg",     "categoria": "Secos",      "palabras_clave": ["fideos spaghetti"]},
    {"nombre": "Aceite girasol",   "cantidad": 2, "unidad": "litro",  "categoria": "Aceites",    "palabras_clave": ["aceite girasol"]},
    {"nombre": "Azúcar",           "cantidad": 2, "unidad": "kg",     "categoria": "Secos",      "palabras_clave": ["azucar"]},
    {"nombre": "Yerba mate",       "cantidad": 1, "unidad": "kg",     "categoria": "Infusiones", "palabras_clave": ["yerba mate"]},
    {"nombre": "Café molido",      "cantidad": 1, "unidad": "unidad", "categoria": "Infusiones", "palabras_clave": ["cafe molido"]},
    {"nombre": "Harina 000",       "cantidad": 2, "unidad": "kg",     "categoria": "Secos",      "palabras_clave": ["harina 000"]},
    {"nombre": "Manteca",          "cantidad": 2, "unidad": "unidad", "categoria": "Lácteos",    "palabras_clave": ["manteca"]},
    {"nombre": "Huevos",           "cantidad": 2, "unidad": "pack",   "categoria": "Lácteos",    "palabras_clave": ["huevos"]},
    {"nombre": "Pollo entero",     "cantidad": 2, "unidad": "kg",     "categoria": "Carnes",     "palabras_clave": ["pollo entero", "pollo s/menudos", "pollo sin menudos", "pollo fresco"]},
    {"nombre": "Carne picada",     "cantidad": 1, "unidad": "kg",     "categoria": "Carnes",     "palabras_clave": ["carne picada", "picada comun", "picada especial", "picada vacuna", "vacuna picada"]},
    {"nombre": "Detergente",       "cantidad": 2, "unidad": "unidad", "categoria": "Limpieza",   "palabras_clave": ["detergente"]},
    {"nombre": "Jabón polvo",      "cantidad": 1, "unidad": "unidad", "categoria": "Limpieza",   "palabras_clave": ["jabon polvo", "jabon en polvo", "detergente polvo", "polvo lavar ropa"]},
    {"nombre": "Papel higienico",  "cantidad": 1, "unidad": "pack",   "categoria": "Higiene",    "palabras_clave": ["papel higienico"]},
    {"nombre": "Shampoo",          "cantidad": 1, "unidad": "unidad", "categoria": "Higiene",    "palabras_clave": ["shampoo"]},
    {"nombre": "Tomate perita lata","cantidad": 2, "unidad": "unidad", "categoria": "Conservas",  "palabras_clave": ["tomate perita lata", "tomate perita", "tomate pera lata", "tomate entero pelado", "tomate triturado lata"]},
    {"nombre": "Atún natural",     "cantidad": 3, "unidad": "unidad", "categoria": "Conservas",  "palabras_clave": ["atun"]},
    {"nombre": "Gaseosa cola",     "cantidad": 3, "unidad": "litro",  "categoria": "Bebidas",    "palabras_clave": ["gaseosa cola"]},
]

# ✏️ 22/12 (2da vuelta): tabla rehecha leyendo las bases de cada promo. Cambió el modelo:
#   - Las promos de MODO no son de un banco: valen con ~19 bancos adheridos (`bancos`), con
#     débito, crédito o prepaga, y NO con dinero en cuenta. Las que la tabla tenía como
#     "BNA 20% ..." eran estas.
#   - Cada promo dice con qué medios vale (`medios`) y, si hace falta, con qué marca (`marcas`).
#     La lógica de quién puede usar qué vive en medios_pago.py.
#   - `solo_productos_seleccionados`: no se descuenta del total (Coto MODO).
#   - `vigente_desde`: para promos de un día puntual (Provincia sáb 26/12).
# `vigente_hasta`: pasada esa fecha `_promos_vigentes` la saca. `compra_minima`: debajo de ese
# total no aplica. Si dos fuentes no coinciden, va el dato más exigente.
# Fuentes (leídas el 22/12/2026):
#   MODO:      bases de cada promo en modo.com.ar/promos (ChangoMás, DIA, Jumbo, Vea, Disco, COTO)
#   Carrefour: carrefour.com.ar/descuentos-bancarios (Cuenta DNI, Mercado Pago, Carrefour Banco)
#   Día:       calcularsueldo.com.ar, "Promociones Día diciembre 2026" (03/12)
#   Provincia: calcularsueldo.com.ar, "Promociones bancarias diciembre 2026" (21/12)
#   Cuenta DNI Chango Más/Coto: calcularsueldo.com.ar, "Supermercados con Cuenta DNI en diciembre 2026"
#   Supervielle: lanacion.com.ar, "Navidad 2026 ..." (19/12) y calcularsueldo (21/12)
# Sin promo propia confirmada en estas cadenas en diciembre (más allá de MODO): Galicia,
# Santander, BBVA, Macro, ICBC, Hipotecario, Comafi, Ualá. Patagonia: solo con plan sueldo.
_FIN_DIC_2026 = "2026-12-31"

# Bancos adheridos a las promos de supermercados de MODO (punto 7 de las bases, pago con QR).
# Banco Provincia NO está. Por NFC, Santa Fe, Credicoop, Entre Ríos, Comafi, San Juan,
# Santa Cruz e Hipotecario aceptan solo Visa.
BANCOS_MODO = [
    "Banco Nación", "Banco Galicia", "Banco Santander", "BBVA", "Banco Macro", "ICBC",
    "Banco Ciudad", "Banco Supervielle", "Banco Credicoop", "Banco Hipotecario", "Banco Comafi",
    "Banco Santa Fe", "Bancor", "Banco Entre Ríos", "Banco San Juan", "Banco Santa Cruz",
    "Banco Columbia", "YOY", "Buepp",
]
_LETRA_CHICA_MODO = ("Pagando con QR de MODO (o NFC en Android) con débito, crédito o prepaga "
                     "del banco. No vale con dinero en cuenta ni transferencia. Tenés que tener "
                     "la cuenta vinculada a MODO y no estar en mora con el banco. El reintegro "
                     "llega a la cuenta en hasta 30 días. El tope es por banco y por mes.")


def _modo(nombre, cadena, dias, pct, tope, minima, hasta=_FIN_DIC_2026, **extra):
    return {"nombre": nombre, "banco": "MODO", "bancos": BANCOS_MODO, "via": "modo",
            "medios": ["debito", "credito", "prepaga"], "descuento_pct": pct,
            "tope_reintegro": tope, "compra_minima": minima, "cadenas_aplica": [cadena],
            "dias_semana": dias, "vigente_hasta": hasta, "letra_chica": _LETRA_CHICA_MODO, **extra}


_SIN_FRESCOS_CARREFOUR = "No incluye carnicería, huevos, fiambrería, frutas, verduras ni electro."
# 22/12 (3ra vuelta): lo que la promo no cubre, por palabra del nombre del producto. Esos
# productos no suman a la base del reintegro ni a la compra mínima. Es una aproximación:
# el usuario escribe los nombres a mano. Ver `_excluido`.
_EXCLUYE_FRESCOS = [
    "carne", "carnes", "picada", "asado", "bife", "bifes", "milanesa", "milanesas", "nalga",
    "cuadril", "vacio", "matambre", "pollo", "pechuga", "muslo", "cerdo", "bondiola",
    "huevo", "huevos", "fiambre", "jamon", "salame", "mortadela",
    "fruta", "frutas", "verdura", "verduras", "banana", "bananas", "manzana", "manzanas",
    "naranja", "naranjas", "mandarina", "mandarinas", "limon", "limones", "pera", "peras",
    "papa", "papas", "cebolla", "cebollas", "zanahoria", "zanahorias", "lechuga", "zapallo",
    "tomate", "tomates", "morron", "ajo",
]
# Si el nombre dice esto, es un envasado aunque nombre una fruta o una verdura.
_NO_FRESCO = {"lata", "jugo", "pure", "salsa", "triturado", "congelado", "congelada",
              "congelados", "fritas", "mermelada", "dulce", "enlatado", "conserva"}


def _excluido(nombre: str, claves) -> bool:
    toks = set(normalizar(nombre).split())
    if toks & _NO_FRESCO:
        return False
    return bool(toks & set(claves))

PROMOS_DEFAULT = [
    # ── MODO (cualquier banco adherido) ──────────────────────────────────────
    _modo("MODO 20% Lunes Chango Más (mín. $75.000)", "Chango Más", [0], 20.0, 25000.0, 75000.0),
    _modo("MODO 20% Vie-Sáb Día (mín. $35.000)",      "Día",        [4, 5], 20.0, 20000.0, 35000.0),
    _modo("MODO 20% Mar-Jue Jumbo (mín. $100.000)",   "Jumbo",      [1, 3], 20.0, 25000.0, 100000.0),
    _modo("MODO 20% Viernes Vea (mín. $100.000)",     "Vea",        [4], 20.0, 25000.0, 100000.0),
    _modo("MODO 20% Vie-Sáb Disco (mín. $100.000)",   "Disco",      [4, 5], 20.0, 25000.0, 100000.0),
    # Solo en productos seleccionados y solo en el local: no se puede descontar del total.
    _modo("MODO 25% Martes Coto (productos seleccionados)", "Coto", [1], 25.0, 0.0, 0.0,
          hasta="2027-02-28", solo_productos_seleccionados=True),

    # ── Banco Provincia / Cuenta DNI ─────────────────────────────────────────
    {"nombre": "Cuenta DNI 10% Miércoles Carrefour (mín. $20.000)", "excluye": _EXCLUYE_FRESCOS, "banco": "Banco Provincia",
     "via": "app", "medios": ["cuenta"], "descuento_pct": 10.0, "tope_reintegro": 0.0,
     "compra_minima": 20000.0, "cadenas_aplica": ["Carrefour"], "dias_semana": [2],
     "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Con Pago Clave DNI o el QR de la app Cuenta DNI. No vale con la Visa débito "
                    "ni con el QR de Mercado Pago. " + _SIN_FRESCOS_CARREFOUR},
    {"nombre": "Cuenta DNI 10% Lunes Día", "banco": "Banco Provincia", "via": "app",
     "medios": ["cuenta"], "descuento_pct": 10.0, "tope_reintegro": 0.0,
     "cadenas_aplica": ["Día"], "dias_semana": [0], "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Con dinero en cuenta desde la app Cuenta DNI."},
    {"nombre": "Cuenta DNI 20% Lunes y Sábado Día (Visa NFC)", "banco": "Banco Provincia",
     "via": "app", "medios": ["debito"], "marcas": ["visa"], "descuento_pct": 20.0,
     "tope_reintegro": 0.0, "cadenas_aplica": ["Día"], "dias_semana": [0, 5],
     "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Pagando con la Visa débito por NFC desde la app Cuenta DNI."},
    {"nombre": "Cuenta DNI 20% Jueves Chango Más", "banco": "Banco Provincia", "via": "app",
     "medios": ["cuenta"], "descuento_pct": 20.0, "tope_reintegro": 0.0,
     "cadenas_aplica": ["Chango Más"], "dias_semana": [3], "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Desde la app Cuenta DNI."},
    {"nombre": "Cuenta DNI 20% Jueves Coto (Visa NFC)", "banco": "Banco Provincia", "via": "app",
     "medios": ["debito"], "marcas": ["visa"], "descuento_pct": 20.0, "tope_reintegro": 0.0,
     "cadenas_aplica": ["Coto"], "dias_semana": [3], "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Pagando con la Visa débito por NFC desde la app Cuenta DNI."},
    # Especial de Navidad: un solo día.
    {"nombre": "Provincia 25% Sábado 26/12 (crédito)", "banco": "Banco Provincia",
     "via": "tarjeta", "medios": ["credito"], "descuento_pct": 25.0, "tope_reintegro": 20000.0,
     "cadenas_aplica": ["Día", "Carrefour", "Chango Más"], "dias_semana": [5],
     "vigente_desde": "2026-12-26", "vigente_hasta": "2026-12-26",
     "letra_chica": "Solo el sábado 26/12, con tarjeta de crédito. Tope $20.000."},

    # ── Mercado Pago (dinero en cuenta, QR de la app) ────────────────────────
    {"nombre": "Mercado Pago 15% Jueves Carrefour (mín. $20.000)", "excluye": _EXCLUYE_FRESCOS, "banco": "Mercado Pago",
     "via": "app", "medios": ["cuenta"], "descuento_pct": 15.0, "tope_reintegro": 0.0,
     "compra_minima": 20000.0, "cadenas_aplica": ["Carrefour"], "dias_semana": [3],
     "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "QR de Mercado Pago con dinero en cuenta, en el local (no Maxi ni online). "
                    + _SIN_FRESCOS_CARREFOUR},
    {"nombre": "Mercado Pago 10% Miércoles Día (mín. $20.000)", "banco": "Mercado Pago",
     "via": "app", "medios": ["cuenta"], "descuento_pct": 10.0, "tope_reintegro": 0.0,
     "compra_minima": 20000.0, "cadenas_aplica": ["Día"], "dias_semana": [2],
     "vigente_hasta": _FIN_DIC_2026, "letra_chica": "Con dinero en cuenta."},

    # ── Personal Pay ─────────────────────────────────────────────────────────
    {"nombre": "Personal Pay 15% Jueves Día (mín. $20.000)", "banco": "Personal Pay",
     "via": "app", "medios": ["cuenta", "prepaga"], "descuento_pct": 15.0,
     "tope_reintegro": 0.0, "compra_minima": 20000.0, "cadenas_aplica": ["Día"],
     "dias_semana": [3], "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Con QR o NFC de la app (Visa prepaga de Personal Pay)."},

    # ── Naranja X (el % y el tope dependen del plan: va el más bajo) ────────
    {"nombre": "Naranja X 20% Martes Día", "banco": "Naranja X", "via": "app",
     "descuento_pct": 20.0, "tope_reintegro": 3000.0, "cadenas_aplica": ["Día"],
     "dias_semana": [1], "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "20%, 25% o 30% según tu plan, con tope de $3.000 a $12.000 por semana. "
                    "Calculamos con el más bajo."},

    # ── Credicoop (Cabal) ────────────────────────────────────────────────────
    {"nombre": "Credicoop 25% Miércoles Día", "banco": "Banco Credicoop", "via": "app",
     "medios": ["debito", "credito"], "marcas": ["cabal"], "descuento_pct": 25.0,
     "tope_reintegro": 15000.0, "cadenas_aplica": ["Día"], "dias_semana": [2],
     "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Con Cabal Credicoop desde la app del banco o MODO. Tope $15.000 por semana."},

    # ── Banco Ciudad ─────────────────────────────────────────────────────────
    {"nombre": "Ciudad 15% Lunes y Jueves Día", "banco": "Banco Ciudad",
     "descuento_pct": 15.0, "tope_reintegro": 0.0, "cadenas_aplica": ["Día"],
     "dias_semana": [0, 3], "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Según la nota de Calcular Sueldo del 3/12; el banco no dice con qué tarjeta. "
                    "Verificalo en la app."},

    # ── Carrefour Banco ──────────────────────────────────────────────────────
    {"nombre": "Carrefour Banco 20% Martes Carrefour (crédito)", "excluye": _EXCLUYE_FRESCOS, "banco": "Carrefour Banco",
     "via": "tarjeta", "medios": ["credito"], "descuento_pct": 20.0, "tope_reintegro": 0.0,
     "cadenas_aplica": ["Carrefour"], "dias_semana": [1], "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Con la tarjeta de crédito Carrefour, en el acto. No vale en Maxi ni con "
                    "billeteras. " + _SIN_FRESCOS_CARREFOUR},
    {"nombre": "Carrefour Banco 15% Viernes Carrefour (Cuenta Digital)", "excluye": _EXCLUYE_FRESCOS, "banco": "Carrefour Banco",
     "via": "app", "medios": ["cuenta"], "descuento_pct": 15.0, "tope_reintegro": 0.0,
     "cadenas_aplica": ["Carrefour"], "dias_semana": [4], "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Con la Cuenta Digital de Carrefour Banco. " + _SIN_FRESCOS_CARREFOUR},
    {"nombre": "Carrefour Banco 10% Sáb-Dom Carrefour (Cuenta Digital)", "excluye": _EXCLUYE_FRESCOS, "banco": "Carrefour Banco",
     "via": "app", "medios": ["cuenta"], "descuento_pct": 10.0, "tope_reintegro": 0.0,
     "cadenas_aplica": ["Carrefour"], "dias_semana": [5, 6], "vigente_hasta": _FIN_DIC_2026,
     "letra_chica": "Con la Cuenta Digital de Carrefour Banco. " + _SIN_FRESCOS_CARREFOUR},

    # ── Banco Supervielle (solo cuotas) ──────────────────────────────────────
    {"nombre": "Supervielle 3 cuotas s/i Cencosud y Chango Más", "banco": "Banco Supervielle",
     "via": "tarjeta", "medios": ["credito"], "descuento_pct": 0.0, "tope_reintegro": 0.0,
     "cadenas_aplica": ["Jumbo", "Disco", "Vea", "Chango Más"], "dias_semana": [],
     "cuotas_sin_interes": 3, "vigente_hasta": _FIN_DIC_2026},
]


def _promos_vigentes(promos: list, hoy: str | None = None) -> list:
    """
    Las promos con `vigente_hasta` mayor o igual a hoy (YYYY-MM-DD), más las que no traen fecha.
    Una promo vencida se descuenta de un total como si existiera: es peor que no tener ninguna.
    22/12: también saca las que todavía no empezaron (`vigente_desde`).
    """
    hoy = hoy or _hoy()
    return [p for p in promos
            if (not p.get("vigente_hasta") or p["vigente_hasta"] >= hoy)
            and (not p.get("vigente_desde") or p["vigente_desde"] <= hoy)]

# Catálogo de bancos/billeteras para la pantalla de selección del usuario.
# "medios": qué puede marcar el usuario en ese banco:
#   "debito" / "credito" → tarjeta (con marca), "cuenta" → dinero en cuenta o saldo de la app.
# "marcas": las marcas de tarjeta que emite (para el selector).
# "modo": si está adherido a las promos de supermercados de MODO.
# "nota": texto corto que se muestra al usuario.
_T = ["visa", "mastercard"]
BANCOS_CATALOGO = [
    {"id": "Banco Nación", "label": "Banco Nación", "medios": ["debito", "credito"],
     "marcas": _T + ["amex"], "modo": True,
     "nota": "Sus promos en súper son las de MODO, con débito o crédito",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    {"id": "Banco Provincia", "label": "Banco Provincia / Cuenta DNI",
     "medios": ["cuenta", "debito", "credito"], "marcas": _T, "modo": False,
     "nota": "Cuenta DNI: la mayoría con dinero en cuenta desde la app. No está en MODO",
     "cadenas_principales": ["Carrefour", "Chango Más", "Coto", "Día"]},
    {"id": "Banco Galicia", "label": "Banco Galicia", "medios": ["debito", "credito"],
     "marcas": _T + ["amex"], "modo": True, "nota": "Promos de MODO",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    {"id": "Banco Santander", "label": "Banco Santander", "medios": ["debito", "credito"],
     "marcas": _T + ["amex"], "modo": True, "nota": "Promos de MODO",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    {"id": "BBVA", "label": "BBVA", "medios": ["debito", "credito"], "marcas": _T,
     "modo": True, "nota": "Promos de MODO",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    {"id": "Banco Macro", "label": "Banco Macro", "medios": ["debito", "credito"], "marcas": _T,
     "modo": True, "nota": "Promos de MODO",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    {"id": "ICBC", "label": "ICBC", "medios": ["debito", "credito"], "marcas": _T, "modo": True,
     "nota": "Promos de MODO",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    {"id": "Banco Ciudad", "label": "Banco Ciudad", "medios": ["debito", "credito"],
     "marcas": _T, "modo": True, "nota": "Promos de MODO y Día lunes y jueves",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    {"id": "Banco Credicoop", "label": "Banco Credicoop", "medios": ["debito", "credito"],
     "marcas": ["cabal", "visa", "mastercard"], "modo": True,
     "nota": "Promos de MODO y Día los miércoles con Cabal",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    {"id": "Banco Supervielle", "label": "Banco Supervielle", "medios": ["debito", "credito"],
     "marcas": _T, "modo": True, "nota": "Promos de MODO y 3 cuotas sin interés en Cencosud",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    # 22/12 (5ta vuelta): adheridos a MODO que faltaban en el catálogo.
    {"id": "Banco Hipotecario", "label": "Banco Hipotecario", "medios": ["debito", "credito"],
     "marcas": _T, "modo": True, "nota": "Promos de MODO",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    {"id": "Banco Comafi", "label": "Banco Comafi", "medios": ["debito", "credito"],
     "marcas": _T, "modo": True, "nota": "Promos de MODO",
     "cadenas_principales": ["Chango Más", "Coto", "Día", "Jumbo", "Disco", "Vea"]},
    {"id": "Banco Patagonia", "label": "Banco Patagonia", "medios": ["debito", "credito"],
     "marcas": _T + ["amex"], "modo": False,
     "nota": "Carrefour los miércoles solo si cobrás el sueldo ahí (no lo calculamos)",
     "cadenas_principales": ["Carrefour"]},
    {"id": "Carrefour Banco", "label": "Carrefour Banco", "medios": ["credito", "cuenta"],
     "marcas": ["mastercard"], "modo": False,
     "nota": "Tarjeta Carrefour los martes y Cuenta Digital viernes y fin de semana",
     "cadenas_principales": ["Carrefour"]},
    # 22/12 (5ta vuelta): sin promo confirmada en súper para diciembre 2026. Se pueden
    # elegir igual, así cuando haya una se carga en PROMOS_DEFAULT y ya cuenta.
    {"id": "Tarjeta Cencosud", "label": "Tarjeta Cencosud", "medios": ["credito"],
     "marcas": ["mastercard"], "modo": False,
     "nota": "Sin promo confirmada en súper para diciembre 2026",
     "cadenas_principales": []},
    # ── Billeteras virtuales ──────────────────────────────────────────────────
    {"id": "Brubank", "label": "Brubank", "medios": ["cuenta", "debito"], "marcas": ["visa"],
     "modo": False, "es_billetera": True,
     "nota": "Sin promo confirmada en súper para diciembre 2026",
     "cadenas_principales": []},
    {"id": "Mercado Pago", "label": "Mercado Pago", "medios": ["cuenta"], "marcas": [],
     "modo": False, "es_billetera": True, "nota": "Con dinero en cuenta y QR de la app",
     "cadenas_principales": ["Carrefour", "Día"]},
    {"id": "Personal Pay", "label": "Personal Pay", "medios": ["cuenta"], "marcas": [],
     "modo": False, "es_billetera": True, "nota": "Día los jueves con QR o NFC",
     "cadenas_principales": ["Día"]},
    {"id": "Naranja X", "label": "Naranja X", "medios": ["cuenta", "credito"],
     "marcas": ["visa", "mastercard"], "modo": False, "es_billetera": True,
     "nota": "Día los martes (el % depende de tu plan)",
     "cadenas_principales": ["Día"]},
    {"id": "Ualá", "label": "Ualá", "medios": ["cuenta"], "marcas": [], "modo": False,
     "es_billetera": True, "nota": "Sin promo confirmada en súper para diciembre 2026",
     "cadenas_principales": []},
]

# ─────────────────────────────────────────────
#  ESTADO GLOBAL (caché en memoria)
# ─────────────────────────────────────────────

_cache: dict = {}   # { dia: (df_suc, prod_path, fecha_str) }  — df_prod NO se guarda en RAM

# ── Concurrencia: un solo lock global para serializar descargas ──────────────
# Problema original: /precargar, /refresh y /comparar podían disparar
# _cargar_o_descargar en paralelo → doble descarga de 325 MB, doble
# ParquetWriter sobre los mismos archivos, OOM en Railway.
_descarga_lock = None          # se inicializa en el primer uso (dentro del event loop)
_descarga_en_progreso: set[int] = set()   # días cuya descarga está activa

# ── Resiliencia de la descarga (roadmap 0.2 / 0.3) ──────────────────────────
# Antes: si la descarga del SEPA fallaba, _bg_descargar logueaba el error y lo
# descartaba → el caché quedaba vacío, la app entera inutilizable y /api/status
# decía "listo: false, en_progreso: false" sin explicar por qué.
SEPA_MAX_REINTENTOS    = int(os.environ.get("SEPA_MAX_REINTENTOS", "3"))
SEPA_BACKOFF_BASE_S    = int(os.environ.get("SEPA_BACKOFF_BASE_S", "30"))
SEPA_FALLBACK_MAX_DIAS = int(os.environ.get("SEPA_FALLBACK_MAX_DIAS", "7"))

# Estado observable de la descarga, por día. Lo consume GET /api/status.
#   { dia: {ultimo_intento, ultimo_error, ultimo_error_ts,
#           intentos_fallidos, ultimo_exito, proximo_reintento} }
_estado_descarga: dict[int, dict] = {}

# Días que están sirviendo datos VIEJOS porque la descarga falló.
#   { dia: "YYYY-MM-DD" }  ← fecha real del parquet en uso
_degradado: dict[int, str] = {}


# ✏️ 22/12 (3ra vuelta): hora argentina. Render corre en UTC: con `datetime.now()`, de 21 a
# 24 h "hoy" era mañana, se aplicaban las promos del día siguiente y /api/dias corría la
# etiqueta "Hoy". Argentina no tiene horario de verano, así que alcanza con UTC-3 fijo
# (sin depender de que el servidor tenga tzdata). Devuelve una fecha sin zona, como antes.
_TZ_AR = timezone(timedelta(hours=-3))


def _ahora() -> datetime:
    return datetime.now(_TZ_AR).replace(tzinfo=None)


def _hoy() -> str:
    return _ahora().strftime("%Y-%m-%d")


# Días en que los súper cierran (MM-DD). No se ofrecen para ir ni cuentan en el mejor día.
FERIADOS_CIERRAN = {"01-01": "Año Nuevo", "05-01": "Día del Trabajador", "12-25": "Navidad"}


def _cerrado(fecha: datetime) -> str | None:
    """El motivo si los súper cierran ese día (feriado), o None."""
    return FERIADOS_CIERRAN.get(fecha.strftime("%m-%d"))


def _estado_promos(hoy: str | None = None) -> dict:
    """
    Hasta cuándo están cargadas las promos de los bancos (22/12, 3ra vuelta).

    PROMOS_DEFAULT se carga a mano y vence a fin de mes. Sin esto, el 1/1 la app
    dejaba de descontar sin decir nada y parecía que ningún banco tenía promos.
    """
    hoy = hoy or _hoy()
    descontables = [p for p in PROMOS_DEFAULT
                    if p.get("descuento_pct", 0) > 0 and medios_pago.descontable(p)]
    hastas = [p["vigente_hasta"] for p in descontables if p.get("vigente_hasta")]
    hasta = max(hastas) if hastas else None
    vigentes = _promos_vigentes(descontables, hoy)
    dias = None
    if hasta:
        dias = (datetime.strptime(hasta, "%Y-%m-%d") - datetime.strptime(hoy, "%Y-%m-%d")).days
    return {
        "cargadas_hasta": hasta,
        "vencidas": not vigentes,
        "vencen_en_dias": dias,
        "aviso": ("Las promos de los bancos no están actualizadas: por ahora no las "
                  "descontamos." if not vigentes else None),
    }


def _ahora_iso() -> str:
    return _ahora().isoformat(timespec="seconds")


def _registrar_intento(dia: int) -> None:
    _estado_descarga.setdefault(dia, {})["ultimo_intento"] = _ahora_iso()


def _registrar_error(dia: int, exc: Exception) -> None:
    e = _estado_descarga.setdefault(dia, {})
    e["ultimo_error"]      = f"{type(exc).__name__}: {exc}"[:500]
    e["ultimo_error_ts"]   = _ahora_iso()
    e["intentos_fallidos"] = e.get("intentos_fallidos", 0) + 1


def _registrar_exito(dia: int, n_suc: Optional[int] = None) -> None:
    e = _estado_descarga.setdefault(dia, {})
    e["ultimo_exito"]      = _ahora_iso()
    e["ultimo_error"]      = None
    e["intentos_fallidos"] = 0
    e.pop("proximo_reintento", None)
    if n_suc is not None:
        e["n_sucursales"] = n_suc


def _aviso_datos(dia: int) -> Optional[str]:
    """Texto listo para mostrar en el frontend cuando los datos no son de hoy."""
    fecha = _degradado.get(dia)
    if not fecha:
        return None
    try:
        d = datetime.strptime(fecha, "%Y-%m-%d")
    except ValueError:
        return f"Datos del {fecha}"
    dias = (datetime.strptime(_hoy(), "%Y-%m-%d") - d).days
    if dias <= 0:
        antig = ""
    elif dias == 1:
        antig = " (de ayer)"
    else:
        antig = f" (de hace {dias} días)"
    return f"El SEPA no respondió: mostrando precios del {d.strftime('%d/%m')}{antig}"

def _prod_path_valido(prod_path: str) -> bool:
    """prod_path es ahora un JSON dict {cadena: path}. Valida que al menos uno exista."""
    if not prod_path:
        return False
    try:
        import json as _j
        paths = _j.loads(prod_path)
        return any(os.path.exists(p) for p in paths.values())
    except Exception:
        return False


def _get_lock():
    """Crea el lock la primera vez que se llama (debe ser dentro del event loop)."""
    global _descarga_lock
    if _descarga_lock is None:
        import asyncio
        _descarga_lock = asyncio.Lock()
    return _descarga_lock


# ─────────────────────────────────────────────
#  FUNCIONES DE PROCESAMIENTO (portadas del CLI)
# ─────────────────────────────────────────────

def normalizar(texto: str) -> str:
    import unicodedata
    if not isinstance(texto, str): return ""
    texto = unicodedata.normalize("NFD", texto)
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    texto = texto.lower().strip()
    texto = re.sub(r"(\d),(\d)", r"\1.\2", texto)
    for pat, rep in [("lts?","l"), ("grs?","g"), ("kgs?","kg"), ("mls?","ml"), (r"\bcc\b","ml")]:
        texto = re.sub(r"\b" + pat + r"\b", rep, texto)
    return re.sub(r"\s+", " ", texto).strip()


_STOPWORDS = {'en', 'al', 'de', 'la', 'el', 'lo', 'un', 'con', 'por', 'para', 'las', 'los', 'del'}

# Tokens de grado: solo ceros repetidos → tipo de harina (000, 0000)
# Se preservan aunque el regex de cantidades los capturaría
_TOKENS_GRADO = re.compile(r'^0+$')

def tokens(texto: str) -> set:
    result = set()
    for t in normalizar(texto).split():
        if len(t) <= 1:
            continue
        if t in _STOPWORDS:
            continue
        # Preservar 000, 0000 (tipos de harina)
        if _TOKENS_GRADO.match(t):
            result.add(t)
            continue
        # Filtrar cantidades con unidad: 1kg, 500ml, 2.5l
        if re.match(r'^\d+[.,]?\d*[lgmk]+$', t):
            continue
        # Filtrar números puros: 1, 250, 1.5
        if re.match(r'^\d+[.,]?\d*$', t):
            continue
        result.add(t)
    return result

# ─────────────────────────────────────────────
#  PARSEO DE CANTIDAD CON UNIDAD
# ─────────────────────────────────────────────

# Factores de conversión a unidad base (gramos, ml o metros)
#
# OJO AL AGREGAR: estas tablas se armaron con la forma de escribir de Carrefour
# y Día, y por eso no conocían la de Coto ("1 Ltr", "400 Grm") ni la del papel
# higiénico ("4 x 80 m"). Medido el 11/09 sobre las 5 fixtures: 90 de 442
# productos quedaban sin métrica, 54 de ellos papel higiénico. Cualquier unidad
# que se agregue acá va también a la alternancia de las regex de abajo — la
# regex es el primer gate y sin ella esta tabla no se consulta nunca.
_UNIDAD_A_GRAMOS = {
    "g": 1, "gramos": 1, "gramo": 1, "gr": 1, "grs": 1, "grm": 1, "grms": 1,
    "kg": 1000, "kilo": 1000, "kilos": 1000,
    "mg": 0.001,
}
_UNIDAD_A_ML = {
    "ml": 1, "cc": 1,
    "l": 1000, "litro": 1000, "litros": 1000, "lt": 1000, "lts": 1000,
    "ltr": 1000, "ltrs": 1000,
}
# Longitud: papel higiénico, film, papel de cocina. Es el 60% de lo que antes
# quedaba sin métrica, y justo el producto del ítem 1.1 (320 m vs 100 m).
_UNIDAD_A_METROS = {
    "m": 1, "mt": 1, "mts": 1, "metro": 1, "metros": 1,
}
# Unidades contables: huevos, rollos, etc. La "base" es la unidad individual.
_UNIDAD_COUNT = {
    "unidad", "unidades", "un", "u", "ud", "uds",
    "huevo", "huevos",
    "rollo", "rollos",
    "paquete", "paquetes", "paq",
    "sobre", "sobres",
    "lata", "latas",
    "botella", "botellas",
    "pack",
}

def _a_base(valor: float, unidad: str) -> tuple[float, str] | None:
    """
    Convierte (valor, unidad) → (valor_base, tipo), con tipo en
    'peso' | 'volumen' | 'longitud' | 'count'.
    Retorna None si la unidad no es reconocida (ej: 'pack' genérico).
    """
    u = unidad.lower().strip()
    if u in _UNIDAD_A_GRAMOS:
        return (valor * _UNIDAD_A_GRAMOS[u], "peso")
    if u in _UNIDAD_A_ML:
        if u in ("ml", "cc") and valor != int(valor):
            # "Coca-Cola Sabor Liviano 1,75 Ml", "Gaseosa ... Suave 2.25cc" (Coto, Tarea 26 paso
            # a2): el título escribe mal la unidad — ningún envase de gaseosa mide 1,75 ml. Leerlo
            # como 1,75 L sería inventar un dato (CLAUDE.md, primera regla invariable); el número
            # de hoy es 1000× menor y no lo es menos. ml/cc de fábrica son enteros: 4,8 g de
            # protector labial o 10 ml de un sachet son reales, pero ni un solo ml/cc fraccionario
            # aparece en ninguna captura o fixture salvo estos dos títulos. Hueco, no invención.
            return None
        return (valor * _UNIDAD_A_ML[u], "volumen")
    if u in _UNIDAD_A_METROS:
        return (valor * _UNIDAD_A_METROS[u], "longitud")
    if u in _UNIDAD_COUNT:
        return (valor, "count")
    return None


# Regex para extraer cantidades de la descripción del producto
# Captura: "500 G", "500gr", "1.5 KG", "0,5kg", "1L", "750ml", "200 CC", etc.
# Alternancia de unidades, COMPARTIDA por _RE_CANT_DESC y _RE_CANT_PACK: antes
# estaba escrita dos veces y agregar una unidad en una sola dejaba el pack sin
# reconocerla. El orden importa — la alternancia se prueba de izquierda a
# derecha, así que las formas largas van primero ("mts" antes que "m", "ml"
# antes que "m"). Tiene que cubrir lo mismo que _UNIDAD_A_*.
_U_ALT = (r"kilos?|kg|gramos?|grms?|grs|gr|g|mg|ml|cc"
          r"|litros?|ltrs?|lts?|l|metros?|mts?|m")

_RE_CANT_DESC = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(" + _U_ALT + r")\b",
    re.IGNORECASE,
)

# "1/2 Kg": sin esto `_RE_CANT_DESC` matchea "2 Kg" y el medio kilo sale de 2 kg (azúcar de Chango
# Más, Tarea 26). Pero "N/M unidad" no siempre es una fracción: en el SEPA (04/05, Coto) hay
# "160/112g" (atún, bruto/escurrido), "9.5/6kg" (lavasecarropas) y "4/ 64g" (tablet). Solo se
# divide la fracción propia de denominador 2 o 4 —la única forma vista como fracción: Chango Más
# "1/2 Kg" y Jumbo "1/2kg"—; el resto sigue como antes. No arranca pegada a letra ni número:
# "hd7767/00" es un modelo.
_RE_CANT_FRACCION = re.compile(
    r"(?<![\w.,/])(\d+)\s*/\s*(\d+)\s*(" + _U_ALT + r")\b",
    re.IGNORECASE,
)
_RE_NUMERO_MIXTO_ANTES = re.compile(r"\d\s+$")

# Regex para unidades contables: "x12 unidades", "12un", "x 6 huevos", "pack x30", etc.
_RE_CANT_COUNT = re.compile(
    r"[xX×]?\s*(\d+)\s*"
    # `u(?=\.)`: Carrefour escribe "4 u." y "18 u.". El punto se exige por
    # lookahead y no se consume — consumiéndolo, el `\b` del final queda entre
    # "." y el fin de la cadena, que no es frontera, y no matchea nunca. Una "u"
    # suelta sin punto no se acepta: matchearía cualquier cosa.
    r"(?:un(?:idades?|\.)?|u(?=\.)|huevos?|ud(?:s)?\.?|rollos?|paquetes?|paq\.?|sobres?|latas?|botellas?|pack)\b",
    re.IGNORECASE,
)

# Regex para doble medida: "6 x 500ml", "4 x 200g", "2x1l"
# El precio SEPA corresponde al pack completo → normalizamos al total.
# La LONGITUD no se multiplica acá: la resuelve `_extraer_cantidades_desc` contra
# los contables del título entero, porque el papel escribe el contable en
# cualquier orden y esta regex solo conoce "N [u.] x M".
_RE_CANT_PACK = re.compile(
    # El contable del medio es opcional: Carrefour escribe tanto "4 x 80 m."
    # como "4 u. x 80 m.". Sin contemplarlo, el segundo caía en la regex simple
    # y daba 80 m en vez de 320 — un $/m cuatro veces más alto. Un hueco se
    # recupera; un número equivocado el usuario no lo puede detectar.
    r"(\d+)\s*(?:u\.|un\.?|unid(?:ades?)?\.?|rollos?)?\s*[xX×]\s*"
    r"(\d+(?:[.,]\d+)?)\s*(" + _U_ALT + r")\b",
    re.IGNORECASE,
)


# ── Contables: cuántos envases declara el título (Tarea 19) ──────────────────
# `_RE_CANT_PACK` solo multiplicaba "N [u.|un|unid|rollos] x M". Medido el 13/09
# en vivo contra las 5 cadenas: de 135 papeles "N u. × M" daba el total en 29, y
# en Día en 0 de 16. Las formas que rompían, todas reales: "30 Mts x 4 Un" (Vea),
# "30 mts 4 uni" y "x4 30 mts" (Carrefour), "80mts 2 Ud." y "30M Boral 4 Ud."
# (Día), "30m 4u", "4 U 30 M" y "24u X 50 M" (Chango Más), "30 M 4 Un" y
# "4 rollos de 30m" (Coto). Por eso se lee el título entero y no la adyacencia.
#
# "4 u.", "30 mts 4 uni", "4 Ud.", "24 Rollos": la palabra tiene que cerrar.
#
# Ninguna arranca en la parte decimal de un número ("1.50 x 2.00 mts": el 50 no
# cuenta nada), pero un punto de abreviatura no es un decimal: "simp.4x90m" son 4
# rollos. Rechazar cualquier punto rompía ese título del SEPA (360 m → 90 m).
_NO_DECIMAL = r"(?<!\d)(?<!\d\.)"

_RE_CONTABLE_PALABRA = re.compile(
    _NO_DECIMAL + r"(\d+)\s*(?:unidades|unidad|unids?|unid|uni|un|uds?|u|rollos?)(?![a-z0-9])",
    re.IGNORECASE,
)
# "x4 30 mts", "Pack X 2 190 Gr.", "473mlx6". La x no puede venir de "4 x 30"
# (eso es _RE_CONTABLE_NX) y el número no puede ser una medida: "x 30 mts" es el
# largo, "30 M X 10 Cm" el ancho del rollo, "bmx 20w50" un código, y un
# porcentaje no cuenta nada: "vegetalex 100% vegetal x226g" (SEPA, 04/05).
_RE_CONTABLE_X = re.compile(
    _NO_DECIMAL + r"(?<!\d\s)[x×]\s*(\d+)(?!\.?\d)(?![a-z])(?!\s*%)"
    r"(?!\s*(?:" + _U_ALT + r"|cm|mm|m2)(?![a-z0-9]))",
    re.IGNORECASE,
)
# "4 x 80 m.", "4x30mts", "2x1.75L": un número pegado a una x que sigue con otro.
# Salvo que sea una medida: "30x30cm" o "20x21x6 cm" no son 30 ni 20 envases. Lo
# encontró la re-medición sobre el SEPA (04/05): "papel p envolver 30x30cm x 30mts"
# pasaba de 30 m a 900 m. Tampoco pegado a letras a la izquierda: "mx6x3am" es un
# código de modelo, y leerlo como 6 envases daba un cable de 6 m en vez de 1. La
# única letra aceptada es una "x" suelta: "sol mayor x4x30mt" son 4 rollos de 30 m.
_RE_CONTABLE_NX = re.compile(
    _NO_DECIMAL + r"(?<![a-wyz])(?<![a-z]x)(\d+)\s*[x×]\s*(?=\d)"
    r"(?!(?:\d+(?:\.\d+)?\s*[x×]\s*)*\d+(?:\.\d+)?\s*(?:cm|mm)(?![a-z0-9]))",
    re.IGNORECASE,
)
# "2x1.75L", "3 X 90 GRS": el "N x M" pelado, sin palabra de unidad entre N y la x.
# No necesita excluir "30x30cm": exige una unidad de _U_ALT, y `cm` no está.
_RE_NXM_PELADO = re.compile(
    _NO_DECIMAL + r"(\d+)\s*[x×]\s*\d+(?:[.,]\d+)?\s*(" + _U_ALT + r")\b",
    re.IGNORECASE,
)


def _contables(desc_norm: str) -> set[int]:
    """Cuántos envases declara el título ("4 u.", "x12", "4 x 30"); solo los mayores que 1."""
    ns: set[int] = set()
    for rx in (_RE_CONTABLE_PALABRA, _RE_CONTABLE_X, _RE_CONTABLE_NX):
        ns.update(int(m.group(1)) for m in rx.finditer(desc_norm))
    return {n for n in ns if n > 1}


# "Six Pack", "Sixpack", "Four Pack", "Eight Pack" (Vea, Tarea 26 paso a2): vocabulario contable en
# inglés que faltaba. Sin él, "Gaseosa Sprite Six Pack 375 Ml" no se reconoce como ambiguo y la
# métrica toma la botella suelta (375 ml) por el precio de las seis — 19 filas medidas en la
# captura de la canasta del 14/09. Solo alimenta `_forma_ambigua`, nunca se multiplica (decisión
# 5 de la Tarea 26: no se lee el número de pack del título para cobrar). "Twopack" y "Twelve Pack"
# quedan afuera: no aparecen junto a una medida de peso/volumen en ningún dato visto.
_RE_PACK_INGLES = re.compile(r"\b(four|six|eight)\s*pack\b", re.IGNORECASE)
_PACK_INGLES_N = {"four": 4, "six": 6, "eight": 8}


def _contables_ingles(desc_norm: str) -> set[int]:
    return {_PACK_INGLES_N[m.group(1).lower()] for m in _RE_PACK_INGLES.finditer(desc_norm)}


def _es_peso_o_volumen(unidad: str) -> bool:
    return (_a_base(1.0, unidad) or (0.0, ""))[1] in ("peso", "volumen")


# Palabras de `_RE_CANT_COUNT` que cuentan envases. En singular no cuentan nada:
# "fernet 1882 botella x 750 ml", "leche etapa 3 lata x 800 g", "fideos n4 308 paq
# 500 grm" — el número es parte del nombre y la palabra describe UN envase. Censo del
# 14/09 (SEPA del 04/05 + capturas en vivo): 11 de 11, y en las 11 la medida que queda
# es la del artículo. Las abreviaturas (un, u., ud) y "pack" no tienen plural.
_ENVASES_CONTABLES = {"unidades", "un", "u", "ud", "uds", "rollos", "paquetes", "sobres",
                      "latas", "botellas", "huevos", "pack"}


def _contables_de_envase(desc_norm: str) -> set[int]:
    """Los contables de `_RE_CANT_COUNT` cuya palabra cuenta envases; solo los mayores que 1."""
    ns: set[int] = set()
    for m in _RE_CANT_COUNT.finditer(desc_norm):
        palabra = re.search(r"[a-z]+\.?$", m.group(0), re.IGNORECASE)
        if (int(m.group(1)) > 1 and palabra
                and palabra.group(0).lower().rstrip(".") in _ENVASES_CONTABLES):
            ns.add(int(m.group(1)))
    return ns


def _forma_ambigua(desc_norm: str) -> bool:
    """
    True si el título declara un peso o volumen Y un contable: "Pack x 4 380 Gr.",
    "95g 4u", "473 CC 6 Unidades". Ahí no se puede decidir si la medida es la de
    UNA unidad o la del total, y la decisión (Santiago, 13/09) es no publicar
    métrica: el mismo Danette x4 se publica "pack x4 95 g." y "Pack x 4 380 Gr.".
    De 36 títulos así leídos a mano el 13/09, 14 daban bien y 22 mal — y en 11 de
    los 14 era casualidad: M ya era el total.

    Excepción: el "N x M" pelado ("2x1.75L", "3 X 90 GRS") no se contradice en
    ningún dato visto — 6 de 6 en la captura del 13/09, y la muestra de ~460
    descripciones del SEPA del 04/05 es toda por unidad. Con palabra de unidad sí
    se contradice ("4 UNID X 210 GRS" es el total; "6 UNI X 473 CC", por lata), así
    que "N u. x M" es ambiguo.

    Un título con una sola medida y ningún contable nunca es ambiguo. La longitud
    tampoco: en el papel "M es por rollo" está verificado.
    """
    if not any(_es_peso_o_volumen(m.group(2)) for m in _RE_CANT_DESC.finditer(desc_norm)):
        return False
    # Un contable falso acá deja un hueco, nunca un número equivocado: por eso solo se
    # descartan formas donde lo que queda es, en todos los casos vistos, la medida del
    # artículo (singular, porcentaje). "3x2" (promo) o "2x48 40 g" siguen siendo ambiguos.
    contables = _contables(desc_norm) | _contables_de_envase(desc_norm) | _contables_ingles(desc_norm)
    if not contables:
        return False
    pelados = {int(m.group(1)) for m in _RE_NXM_PELADO.finditer(desc_norm)
               if _es_peso_o_volumen(m.group(2))}
    return not contables <= pelados


def _extraer_cantidades_desc(desc_norm: str) -> list[tuple[float, str]]:
    """
    Extrae todas las cantidades con unidad de una descripción normalizada.
    Ej: "leche entera 1 l la serenisima" → [(1000.0, 'volumen')]
        "huevos x12 unidades" → [(12.0, 'count')]
        "agua 6 x 500ml" → [(3000.0, 'volumen')]  ← pack completo
        "papel higienico 30 mts x 4 un" → [(120.0, 'longitud')]  ← 4 rollos de 30 m
        "postre danette pack x4 95 g." → []  ← ¿95 g cada pote o en total? No se sabe
        "azucar rubio azucel organica 1/2 kg" → [(500.0, 'peso')]  ← no 2 kg
    """
    # Peso o volumen con un contable: la forma del título no deja decidir si la medida
    # es de una unidad o del total, y no se publica métrica (decisión del 13/09, ver
    # `_forma_ambigua`). Un hueco es recuperable; un número equivocado, no.
    if _forma_ambigua(desc_norm):
        return []

    resultados: list = []
    posiciones_usadas: set[int] = set()  # evita que _RE_CANT_DESC reparse lo ya capturado
    # Longitudes halladas: (posición en `resultados`, metros por unidad, valor sin
    # contables). Se resuelven al final contra los contables del título entero.
    longitudes: list[tuple[int, float, float]] = []

    # Doble medida tiene prioridad: "6 x 500ml" → 3000ml (precio del pack completo)
    for m in _RE_CANT_PACK.finditer(desc_norm):
        try:
            n_pack = int(m.group(1))
            val_unit = float(m.group(2).replace(",", "."))
            unidad = m.group(3)
            base = _a_base(val_unit * n_pack, unidad)
            if base:
                if base[1] == "longitud":
                    longitudes.append((len(resultados), _a_base(val_unit, unidad)[0], base[0]))
                    resultados.append(None)
                else:
                    resultados.append(base)
                posiciones_usadas.update(range(m.start(), m.end()))
        except ValueError:
            pass

    # Fracción propia ("1/2 kg", "3/4 kg"): n/d. Las posiciones quedan usadas para que el "2 kg" de
    # adentro no se lea solo. Número mixto ("1 1/2 kg", no visto en ningún dato): hueco — ni 500 g ni
    # 2 kg, que es lo que daría leer una parte sola.
    for m in _RE_CANT_FRACCION.finditer(desc_norm):
        if m.start() in posiciones_usadas:
            continue
        n, d = int(m.group(1)), int(m.group(2))
        if not (0 < n < d and d in (2, 4)):
            continue            # "160/112g", "9.5/6kg": no es una fracción, sigue como antes
        posiciones_usadas.update(range(m.start(), m.end()))
        if _RE_NUMERO_MIXTO_ANTES.search(desc_norm[:m.start()]):
            continue
        base = _a_base(n / d, m.group(3))
        if base:
            resultados.append(base)

    for m in _RE_CANT_DESC.finditer(desc_norm):
        if m.start() in posiciones_usadas:
            continue  # ya capturado como pack
        try:
            val = float(m.group(1).replace(",", "."))
            unidad = m.group(2)
            base = _a_base(val, unidad)
            if base:
                if base[1] == "longitud":
                    longitudes.append((len(resultados), base[0], base[0]))
                    resultados.append(None)
                else:
                    resultados.append(base)
        except ValueError:
            pass

    # Longitud: N rollos × M metros, en cualquier orden. "M es por rollo" está
    # verificado en el papel: sin contraejemplos en 135 títulos de las 5 cadenas, y
    # coincide con activePrice/referencePrice de Coto en todos los cruces por EAN.
    # Solo longitud: en peso y volumen la misma forma es ambigua (`_forma_ambigua`).
    # Cada longitud queda en su posición: reordenar cambia qué métrica gana
    # ("mamadera 250ml 3m" son 3 meses, y la métrica tiene que seguir siendo ml).
    # m² no se convierte: "paq 8 m2" no es una longitud (Tarea 22).
    if longitudes:
        metros = {por_unidad for _, por_unidad, _ in longitudes}
        contables = _contables(desc_norm)
        for pos, por_unidad, sin_contables in longitudes:
            if len(metros) > 1:
                resultados[pos] = (sin_contables, "longitud")      # varias medidas: como antes
            elif len(contables) == 1:
                resultados[pos] = (por_unidad * next(iter(contables)), "longitud")
            elif not contables:
                resultados[pos] = (por_unidad, "longitud")
            # Dos contables distintos: no se sabe cuántos rollos son → sin longitud.
        resultados = [r for r in resultados if r is not None]

    for m in _RE_CANT_COUNT.finditer(desc_norm):
        try:
            val = float(m.group(1))
            if val > 0:
                resultados.append((val, "count"))
        except ValueError:
            pass
    return resultados


def _score_cantidad(item_cant: float, item_unidad: str,
                    desc_norm_series: "pd.Series",
                    cache: dict | None = None,
                    cantidad_pack: int | None = None) -> "pd.Series":
    """
    Vectorizado sobre una Series de descripciones normalizadas.
    Retorna una Series float con valores:
      +0.25  → cantidad exacta del ítem presente en la descripción
      +0.10  → cantidad equivalente (ej: 500g cuando el ítem pide 0.5 kg)
       0.0   → no hay cantidad parseable en la descripción (sin penalización)
      -0.20  → hay cantidad en la descripción pero fuera del ±30% (penaliza)

    cantidad_pack: para ítems con unidad "pack", la cantidad interna esperada
                   (ej: 12 para "pack de 12 huevos"). Permite discriminar x6 vs x12 vs x30.
    """
    base_item = _a_base(item_cant, item_unidad)

    # ── Caso especial: pack con cantidad interna conocida ─────────────────────
    # Si el item es "pack" y se especificó cantidad_pack, scorear por la cantidad
    # interna del pack (ej: x6, x12, x30) en lugar del número de packs.
    if base_item is None and item_unidad.lower() in _UNIDAD_COUNT and cantidad_pack:
        val_item = float(cantidad_pack)
        scores = pd.Series(0.0, index=desc_norm_series.index)
        for idx, desc in desc_norm_series.items():
            cantidades = (cache.get(desc) if cache else None) or _extraer_cantidades_desc(desc)
            if not cantidades:
                continue
            mejor = None
            for val_desc, tipo_desc in cantidades:
                if tipo_desc != "count" or val_desc <= 0:
                    continue
                ratio = val_desc / val_item
                if abs(ratio - 1.0) < 0.02:
                    mejor = max(mejor, 0.25) if mejor is not None else 0.25
                elif abs(ratio - 1.0) < 0.30:
                    mejor = max(mejor, 0.10) if mejor is not None else 0.10
                else:
                    mejor = max(mejor, -0.20) if mejor is not None else -0.20
            scores.at[idx] = mejor if mejor is not None else 0.0
        return scores

    if base_item is None:
        # unidad no métrica sin cantidad_pack → sin scoring de cantidad
        return pd.Series(0.0, index=desc_norm_series.index)

    val_item, tipo_item = base_item
    if val_item <= 0:
        return pd.Series(0.0, index=desc_norm_series.index)

    scores = pd.Series(0.0, index=desc_norm_series.index)

    for idx, desc in desc_norm_series.items():
        cantidades = (cache.get(desc) if cache else None) or _extraer_cantidades_desc(desc)
        if not cantidades:
            continue  # sin info de cantidad → score neutro (0)

        mejor = None
        for val_desc, tipo_desc in cantidades:
            if tipo_desc != tipo_item:
                continue
            if val_desc <= 0:
                continue
            ratio = val_desc / val_item
            if abs(ratio - 1.0) < 0.02:
                mejor = max(mejor, 0.25) if mejor is not None else 0.25
            elif abs(ratio - 1.0) < 0.30:
                mejor = max(mejor, 0.10) if mejor is not None else 0.10
            else:
                mejor = max(mejor, -0.20) if mejor is not None else -0.20

        scores.at[idx] = mejor if mejor is not None else 0.0

    return scores


def _normalizar_col_vec(serie: pd.Series) -> pd.Series:
    s = serie.fillna("").astype(str).str.lower()
    s = s.str.normalize("NFD").str.encode("ascii", errors="ignore").str.decode("ascii")
    s = s.str.replace(r"(\d),(\d)", r"\1.\2", regex=True)
    for pat, rep in [("lts?","l"), ("grs?","g"), ("kgs?","kg"), ("mls?","ml"), (r"\bcc\b","ml")]:
        s = s.str.replace(pat, rep, regex=True)
    return s.str.replace(r"\s+", " ", regex=True).str.strip()


def _precio_a_float_vec(serie: pd.Series) -> pd.Series:
    s = serie.fillna("").astype(str).str.strip().str.replace(" ", "", regex=False)
    europeo = s.str.contains(r"\d\.\d{3},", regex=True)
    s = s.copy()
    s[europeo]  = s[europeo].str.replace(".", "", regex=False).str.replace(",", ".", regex=False)
    s[~europeo] = s[~europeo].str.replace(",", ".", regex=False)
    return pd.to_numeric(s, errors="coerce")


def asignar_cadena(razon: str, bandera: str = "") -> Optional[str]:
    """
    Asigna cadena comercial a partir de razon_social y/o bandera.
    Prioriza la bandera cuando está disponible porque resuelve ambigüedades:
    - Cencosud opera Jumbo, Disco y Vea con la misma razon social
    - DORINKA opera Carrefour y Chango Más con la misma razon social
    """
    # Primero intentar por bandera (más específica)
    if isinstance(bandera, str) and bandera.strip():
        up_b = bandera.upper()
        for cadena, kws in CADENAS_BANDERA_KEYWORDS.items():
            if any(k.upper() in up_b for k in kws):
                return cadena

    # Fallback a razon social (detecta la empresa pero puede ser ambigua)
    if isinstance(razon, str) and razon.strip():
        up_r = razon.upper()
        # Para Cencosud sin bandera identificable, defaultear a Vea
        # (la más común en el interior del país)
        if any(k.upper() in up_r for k in ["CENCOSUD"]):
            return "Vea"
        for cadena, kws in CADENAS_KEYWORDS.items():
            if cadena in ("Jumbo", "Disco", "Vea"):
                continue  # ya manejado arriba
            if any(k.upper() in up_r for k in kws):
                return cadena

    return None


def _leer_csv_desde_bytes(data: bytes) -> Optional[pd.DataFrame]:
    try:
        muestra = data[:4096].decode("utf-8", errors="ignore")
        sep = "|" if muestra.count("|") > muestra.count(",") else ","
        return pd.read_csv(io.BytesIO(data), sep=sep, dtype=str, low_memory=False,
                           encoding="utf-8", on_bad_lines="skip")
    except Exception:
        return None


def _detectar_sep(data: bytes) -> str:
    muestra = data[:4096].decode("utf-8", errors="ignore")
    return "|" if muestra.count("|") > muestra.count(",") else ","


def _procesar_productos_chunked(z_inner, csv_name: str, cadena: str,
                                writers_prod: dict, schema_prod) -> int:
    """
    Lee el CSV de productos en chunks y guarda SOLO el precio mínimo por
    descripción normalizada. Esto reduce 12M filas → ~50-100k filas únicas,
    que es todo lo que necesita _buscar_precios.

    Estrategia anti-OOM: min_precios se vacía (flush) al parquet cada
    FLUSH_CADA entradas. Así el dict nunca supera ~50k entradas en RAM,
    incluso para comercios con 500 sucursales × 25k productos.
    El parquet puede quedar con duplicados entre flushes, pero _buscar_precios
    ya toma el mínimo por cadena vía groupby, así que no afecta la correctitud.
    """
    FLUSH_CADA = 50_000  # máximo de entradas en min_precios antes de vaciar a disco

    def _flush(min_precios: dict, writer, n_total: int) -> int:
        if not min_precios:
            return n_total
        rows = [(do, pr, cadena, pr, dn) for dn, (pr, do) in min_precios.items()]
        df_flush = pd.DataFrame(rows, columns=[
            "productos_descripcion", "productos_precio_lista",
            "_cadena", "_precio", "_desc_norm"])
        writer.write_table(
            pa.Table.from_pandas(df_flush, schema=schema_prod, preserve_index=False))
        n = len(df_flush)
        del df_flush
        return n_total + n

    try:
        with z_inner.open(csv_name) as f_peek:
            muestra = f_peek.read(4096).decode("utf-8", errors="ignore")
        sep = "|" if muestra.count("|") > muestra.count(",") else ","

        col_desc = col_precio = None
        min_precios: dict[str, tuple[float, str]] = {}  # desc_norm -> (precio_min, desc_orig)
        writer = writers_prod[cadena]
        n_total = 0

        with z_inner.open(csv_name) as f_csv:
            for chunk in pd.read_csv(f_csv, sep=sep, dtype=str, low_memory=False,
                                     encoding="utf-8", on_bad_lines="skip",
                                     chunksize=10_000):
                chunk.columns = [c.strip().lower().replace(" ", "_") for c in chunk.columns]

                if col_desc is None:
                    col_desc   = next((c for c in chunk.columns if "descripcion" in c), None)
                    col_precio = next((c for c in chunk.columns if "precio_lista" in c), None)
                if not col_desc or not col_precio:
                    break

                chunk["_precio"] = _precio_a_float_vec(chunk[col_precio]).astype("float64")
                # Filtrar precios imposibles: < 10 (error de parseo) o > 500_000 (dato corrupto)
                chunk = chunk[(chunk["_precio"] >= 10) & (chunk["_precio"] <= 500_000)]
                if chunk.empty:
                    continue

                chunk["_desc_norm"] = _normalizar_col_vec(chunk[col_desc]).astype(str)
                chunk["_desc_orig"] = chunk[col_desc].fillna("").astype(str)

                for dn, do, pr in chunk[["_desc_norm", "_desc_orig", "_precio"]].itertuples(index=False, name=None):
                    existing = min_precios.get(dn)
                    if existing is None or pr < existing[0]:
                        min_precios[dn] = (pr, do)

                del chunk

                # Flush parcial si el dict creció demasiado
                if len(min_precios) >= FLUSH_CADA:
                    n_total = _flush(min_precios, writer, n_total)
                    min_precios.clear()
                    gc.collect()

        # Flush final con lo que quedó
        n_total = _flush(min_precios, writer, n_total)
        min_precios.clear()
        gc.collect()
        return n_total

    except Exception as e:
        log.warning(f"  Productos chunked {csv_name}: {e}")
        return 0


def _clasificar_csv(df: pd.DataFrame, nombre: str) -> str:
    cols = set(df.columns)
    if any(c in cols for c in ["comercio_razon_social","comercio_cuit","comercio_bandera_nombre"]):
        return "comercio"
    if any(c in cols for c in ["sucursales_nombre","sucursales_calle","sucursales_provincia"]):
        return "sucursal"
    if any(c in cols for c in ["productos_descripcion","productos_precio_lista","productos_ean"]):
        return "producto"
    n = nombre.lower()
    if "sepa_1" in n: return "comercio"
    if "sepa_2" in n: return "sucursal"
    if "sepa_3" in n: return "producto"
    return "desconocido"


def _descargar_y_procesar(dia: int) -> tuple:
    """
    Descarga el ZIP SEPA y lo procesa en modo streaming con PyArrow.

    Estrategia para usar <200MB de RAM (vs ~1.5GB en batch):
    - Procesa un comercio a la vez (un ZIP interno = un comercio)
    - Filtra inmediatamente los que no son cadenas objetivo
    - Escribe directo al Parquet sin acumular DataFrames en listas
    - Libera memoria de cada chunk antes de leer el siguiente
    """
    url      = SEPA_URLS[dia]
    zip_path = os.path.join(CACHE_DIR, f"sepa_dia{dia}_tmp.zip")
    cache_base = os.path.join(CACHE_DIR, f"sepa_dia{dia}_{_ahora().strftime('%Y-%m-%d')}")
    path_suc  = cache_base + "_suc.parquet"
    path_prod = cache_base + "_prod.parquet"

    # Descargar — escribe a .tmp y solo renombra si el ZIP es válido
    zip_tmp = zip_path + ".tmp"
    log.info(f"Descargando SEPA dia {dia}: {url}")
    try:
        # timeout=(connect, read). Antes era un único 600 que aplicaba también al
        # connect: con el portal caído cada intento colgaba ~10 min y cualquier
        # backoff arriba de esto era inservible.
        resp = requests.get(url, stream=True, timeout=(15, 600))
        resp.raise_for_status()
        total_bytes = int(resp.headers.get("content-length", 0))
        descargado  = 0
        with open(zip_tmp, "wb") as f:
            for chunk in resp.iter_content(chunk_size=2 * 1024 * 1024):
                if chunk:
                    f.write(chunk)
                    descargado += len(chunk)
                    if total_bytes and descargado % (20 * 1024 * 1024) < 2 * 1024 * 1024:
                        log.info(f"  Descargando {descargado/total_bytes*100:.0f}%")
        # Verificar integridad: tamaño y firma ZIP válida
        if total_bytes and descargado < total_bytes:
            raise ValueError(
                f"Descarga truncada: esperados {total_bytes:,} B, recibidos {descargado:,} B"
            )
        with open(zip_tmp, "rb") as f:
            magic = f.read(4)
        if magic[:2] != b"PK":
            raise ValueError(f"El archivo descargado no es un ZIP válido (magic={magic!r})")
        os.replace(zip_tmp, zip_path)  # atómico
        log.info(f"Descarga completa y verificada: {descargado/1024**2:.0f} MB")
    except Exception:
        # Limpiar .tmp para no dejar basura en disco
        try: os.remove(zip_tmp)
        except FileNotFoundError: pass
        raise

    # Schemas PyArrow para escritura incremental sin acumular en RAM
    schema_suc = pa.schema([
        pa.field("id_comercio",             pa.int32()),
        pa.field("id_sucursal",             pa.int32()),
        pa.field("comercio_razon_social",   pa.string()),
        pa.field("comercio_bandera_nombre", pa.string()),
        pa.field("sucursales_provincia",    pa.string()),
        pa.field("sucursales_latitud",      pa.float32()),
        pa.field("sucursales_longitud",     pa.float32()),
    ])
    schema_prod = pa.schema([
        pa.field("productos_descripcion",   pa.string()),
        pa.field("productos_precio_lista",  pa.float64()),
        pa.field("_cadena",                 pa.string()),
        pa.field("_precio",                 pa.float64()),
        pa.field("_desc_norm",              pa.string()),
    ])

    path_suc_tmp  = path_suc  + ".tmp"
    writer_suc  = pq.ParquetWriter(path_suc_tmp, schema_suc, compression="snappy")
    # Un parquet por cadena → PyArrow puede leer solo el archivo de la cadena relevante
    cadenas_nombres = list(CADENAS_KEYWORDS.keys())
    writers_prod: dict[str, pq.ParquetWriter] = {}
    paths_prod_tmp: dict[str, str] = {}
    for _cad in cadenas_nombres:
        _p = cache_base + f"_prod_{_cad}.parquet.tmp"
        paths_prod_tmp[_cad] = _p
        writers_prod[_cad] = pq.ParquetWriter(_p, schema_prod, compression="snappy")
    n_suc = n_prod = errores = 0
    n_prod_por_cadena: dict = {c: 0 for c in cadenas_nombres}
    n_zips_por_cadena: dict = {c: 0 for c in cadenas_nombres}
    n_zips_sin_cadena = 0

    # Abrir el ZIP outer con un fd persistente y borrarlo del directorio
    # antes de procesar. En Linux, os.remove() elimina el nombre del
    # directorio pero el inode (y el contenido) permanece mientras el fd
    # esté abierto. Así liberamos ~310MB de espacio en tmpfs/disco durante
    # el procesamiento sin perder acceso al contenido.
    _fz_outer = open(zip_path, "rb")
    try:
        os.remove(zip_path)
        log.info("ZIP outer removido del filesystem (fd sigue abierto) — ~310MB liberados")
    except Exception as e:
        log.warning(f"No se pudo remover ZIP outer: {e}")

    with zipfile.ZipFile(_fz_outer) as z_outer:
        inner_zips = [n for n in z_outer.namelist()
                      if n.lower().endswith(".zip") and not n.endswith("/")]
        log.info(f"ZIPs internos: {len(inner_zips)} — procesando en streaming")

        inner_tmp = os.path.join(CACHE_DIR, f"_inner_tmp_dia{dia}.zip")

        for i, inner_name in enumerate(inner_zips):
            try:
                # ── Extraer ZIP interno a disco en lugar de cargarlo en RAM ──
                # z_outer.read() cargaría el ZIP entero en un bytes() → pico de RAM.
                # Con open()+shutil.copyfileobj escribimos en chunks de 4 MB.
                import shutil
                with z_outer.open(inner_name) as src, open(inner_tmp, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=4 * 1024 * 1024)

                # Verificar firma ZIP mínima
                with open(inner_tmp, "rb") as f:
                    magic = f.read(2)
                if magic != b"PK":
                    errores += 1
                    continue

                df_com = df_suc_c = None
                csv_producto = None
                try:
                    with zipfile.ZipFile(inner_tmp) as z_inner:
                        # Primer pass: clasificar CSVs leyendo solo la cabecera (2KB)
                        # para detectar cadena ANTES de leer los productos (pesados)
                        for csv_name in z_inner.namelist():
                            if not csv_name.lower().endswith(".csv"): continue
                            with z_inner.open(csv_name) as _fh:
                                raw_head = _fh.read(2048)  # solo 2KB, sin descomprimir el CSV entero
                            sep_h = _detectar_sep(raw_head)
                            try:
                                head_df = pd.read_csv(
                                    io.BytesIO(raw_head), sep=sep_h, dtype=str,
                                    nrows=1, on_bad_lines="skip")
                                head_df.columns = [c.strip().lower().replace(" ","_")
                                                   for c in head_df.columns]
                                t = _clasificar_csv(head_df, csv_name)
                            except Exception:
                                t = "desconocido"
                            del raw_head

                            if t == "producto":
                                csv_producto = csv_name  # leer después en chunks
                            elif t in ("comercio", "sucursal"):
                                with z_inner.open(csv_name) as _fc:
                                    df_tmp = _leer_csv_desde_bytes(_fc.read())
                                if df_tmp is None or df_tmp.empty: continue
                                df_tmp.columns = [c.strip().lower().replace(" ","_")
                                                  for c in df_tmp.columns]
                                if t == "comercio":   df_com   = df_tmp
                                elif t == "sucursal": df_suc_c = df_tmp

                        if csv_producto is None:
                            continue

                        # Detectar cadena antes de leer productos
                        razon   = str((df_com["comercio_razon_social"].iloc[0]
                                       if df_com is not None and "comercio_razon_social" in df_com.columns
                                       else "") or "")
                        bandera = str((df_com["comercio_bandera_nombre"].iloc[0]
                                       if df_com is not None and "comercio_bandera_nombre" in df_com.columns
                                       else "") or "")
                        cadena = asignar_cadena(razon, bandera)
                        if not cadena:
                            n_zips_sin_cadena += 1
                            log.warning(f"[ZIP {i+1}/{len(inner_zips)}] SKIP razon={razon[:50]!r} bandera={bandera[:30]!r}")
                            continue  # no es cadena objetivo — no leer productos

                        n_zips_por_cadena[cadena] = n_zips_por_cadena.get(cadena, 0) + 1
                        log.warning(f"[ZIP {i+1}/{len(inner_zips)}] MATCH cadena={cadena} razon={razon[:50]!r}")

                        # ── Sucursales ────────────────────────────────────────
                        if df_suc_c is not None:
                            try:
                                for col in ["id_comercio","id_sucursal"]:
                                    if col in df_suc_c.columns:
                                        df_suc_c[col] = pd.to_numeric(df_suc_c[col], errors="coerce").fillna(0).astype("int32")
                                    else:
                                        df_suc_c[col] = 0
                                for col in ["sucursales_latitud","sucursales_longitud"]:
                                    if col in df_suc_c.columns:
                                        df_suc_c[col] = pd.to_numeric(df_suc_c[col], errors="coerce").astype("float32")
                                    else:
                                        df_suc_c[col] = float("nan")
                                for col, val in [("comercio_razon_social", razon),
                                                 ("comercio_bandera_nombre", bandera),
                                                 ("sucursales_provincia", "")]:
                                    if col not in df_suc_c.columns:
                                        df_suc_c[col] = val
                                    df_suc_c[col] = df_suc_c[col].fillna("").astype(str)
                                cols_s = ["id_comercio","id_sucursal","comercio_razon_social",
                                          "comercio_bandera_nombre","sucursales_provincia",
                                          "sucursales_latitud","sucursales_longitud"]
                                df_suc_out = df_suc_c[cols_s].drop_duplicates(["id_comercio","id_sucursal"])
                                writer_suc.write_table(
                                    pa.Table.from_pandas(df_suc_out, schema=schema_suc, preserve_index=False))
                                n_suc += len(df_suc_out)
                            except Exception as e:
                                log.warning(f"  Suc {inner_name}: {e}")

                        # ── Productos en chunks — nunca carga el CSV completo ──
                        n_prod += _procesar_productos_chunked(
                            z_inner, csv_producto, cadena, writers_prod, schema_prod)

                finally:
                    try: os.remove(inner_tmp)
                    except FileNotFoundError: pass
                    del df_com, df_suc_c
                    gc.collect()

            except Exception as e:
                errores += 1
                log.warning(f"Error ZIP {inner_name}: {e}")

            if (i + 1) % 5 == 0:
                log.info(f"  {i+1}/{len(inner_zips)} — suc:{n_suc:,} prod:{n_prod:,}")

            # Liberar DataFrames del comercio procesado antes del siguiente
            gc.collect()

    _fz_outer.close()  # liberar el fd del ZIP outer

    writer_suc.close()
    for w in writers_prod.values():
        w.close()
    # zip_path ya fue removido del filesystem antes del procesamiento
    for p in [os.path.join(CACHE_DIR, f"_inner_tmp_dia{dia}.zip")]:
        try: os.remove(p)
        except Exception: pass

    log.warning(f"[DIAG] ZIPs sin cadena: {n_zips_sin_cadena}, con cadena: {n_zips_por_cadena}")
    log.warning(f"Streaming completo: {n_suc:,} suc, {n_prod:,} prod, {errores} errores")
    if n_prod == 0:
        for p in list(paths_prod_tmp.values()) + [path_suc_tmp]:
            try: os.remove(p)
            except FileNotFoundError: pass
        raise ValueError("No se encontraron productos válidos en el ZIP")

    # Validar y promover cada parquet por cadena
    paths_prod_final: dict[str, str] = {}
    for cad, tmp_p in paths_prod_tmp.items():
        final_p = cache_base + f"_prod_{cad}.parquet"
        try:
            pq.read_metadata(tmp_p)
            os.replace(tmp_p, final_p)
            paths_prod_final[cad] = final_p
        except Exception as e:
            log.warning(f"Parquet {cad} inválido, se descarta: {e}")
            try: os.remove(tmp_p)
            except FileNotFoundError: pass

    try:
        pq.read_metadata(path_suc_tmp)
        os.replace(path_suc_tmp, path_suc)
    except Exception as e:
        raise ValueError(f"Parquet sucursales inválido: {e}") from e

    if not paths_prod_final:
        raise ValueError("Ningún parquet de productos válido generado")

    df_suc = pd.read_parquet(path_suc)
    log.info(f"Sucursales cargadas en memoria: {len(df_suc):,}")
    # prod_path ahora es un dict serializado como JSON string
    import json
    return df_suc, json.dumps(paths_prod_final)


def _cache_utilizable(dia: int, fecha_cache: str, prod_path: str) -> bool:
    """
    ¿Sirve esta entrada de caché?

    Antes la condición era simplemente `fecha_cache == hoy`. Con el fallback del
    roadmap 0.2 también aceptamos datos viejos, pero SOLO si el día está marcado
    como degradado — así un parquet viejo no se cuela silenciosamente cuando la
    descarga del día sí funcionó. Sin esto, cachear datos viejos haría que cada
    request los descarte y vuelva a intentar la descarga.
    """
    if not _prod_path_valido(prod_path):
        return False
    if fecha_cache == _hoy():
        return True
    return _degradado.get(dia) == fecha_cache


def _buscar_parquet_fallback(dia: int) -> Optional[tuple]:
    """
    Roadmap 0.2 — Busca en CACHE_DIR el parquet utilizable más reciente para
    servir datos viejos cuando la descarga del SEPA falla.

    Orden de preferencia:
      1. Mismo día de la semana, fecha anterior (dataset equivalente).
      2. Cualquier otro día, la fecha más reciente. Los precios del SEPA no
         dependen del weekday — el `dia` solo selecciona promos en _analizar().
         En Render /tmp se borra al dormirse, así que sin este paso el fallback
         casi nunca encontraría nada.

    Descarta lo más viejo que SEPA_FALLBACK_MAX_DIAS.
    Devuelve (df_suc, prod_path_json, fecha) o None.
    """
    import glob, json as _json

    hoy    = _hoy()
    hoy_dt = datetime.strptime(hoy, "%Y-%m-%d")

    candidatos: list[tuple[str, int, str]] = []   # (fecha, dia_archivo, cache_base)
    for suc_path in glob.glob(os.path.join(CACHE_DIR, "sepa_dia*_*_suc.parquet")):
        m = re.match(r"sepa_dia(\d+)_(\d{4}-\d{2}-\d{2})_suc\.parquet$",
                     os.path.basename(suc_path))
        if not m:
            continue
        dia_arch, fecha = int(m.group(1)), m.group(2)
        if dia_arch == dia and fecha == hoy:
            continue          # es justo el que acaba de fallar
        try:
            antiguedad = (hoy_dt - datetime.strptime(fecha, "%Y-%m-%d")).days
        except ValueError:
            continue
        if antiguedad < 0 or antiguedad > SEPA_FALLBACK_MAX_DIAS:
            continue
        candidatos.append((fecha, dia_arch, suc_path[: -len("_suc.parquet")]))

    if not candidatos:
        log.warning(f"[FALLBACK] No hay parquets viejos utilizables en {CACHE_DIR}")
        return None

    # Mismo weekday primero; dentro de cada grupo, la fecha más reciente
    candidatos.sort(key=lambda c: (
        0 if c[1] == dia else 1,
        -datetime.strptime(c[0], "%Y-%m-%d").toordinal(),
    ))

    for fecha, dia_arch, cache_base in candidatos:
        suc_path   = cache_base + "_suc.parquet"
        paths_prod = {}
        for cad in CADENAS_KEYWORDS.keys():
            pp = cache_base + f"_prod_{cad}.parquet"
            if os.path.exists(pp):
                paths_prod[cad] = pp
        if not paths_prod:
            continue
        try:
            pq.read_metadata(suc_path)
            for pp in paths_prod.values():
                pq.read_metadata(pp)
            df_suc = pd.read_parquet(suc_path)
        except Exception as e:
            log.warning(f"[FALLBACK] Parquet {os.path.basename(cache_base)} inválido: {e}")
            continue
        log.warning(
            f"[FALLBACK] Sirviendo datos VIEJOS del {fecha} (archivo del día {dia_arch}) "
            f"para el día {dia}: {len(df_suc):,} sucursales, {len(paths_prod)} cadenas"
        )
        return df_suc, _json.dumps(paths_prod), fecha

    log.warning("[FALLBACK] Había candidatos pero ninguno resultó legible")
    return None


class SepaSinCache(RuntimeError):
    """El SEPA no está en caché y este camino no tiene permitido salir a bajarlo."""


def _cargar_o_descargar(dia: int, permitir_fallback: bool = True,
                        permitir_descarga: bool = True) -> tuple:
    """
    Devuelve (df_suc, prod_path). df_prod NO se cachea en RAM.

    `permitir_fallback=False` lo usa _bg_descargar para que cada reintento sea
    una descarga real: el fallback recién se aplica cuando se agotan todos.

    `permitir_descarga=False` lo usa /api/comparar: sirve lo que ya esté en
    memoria o en disco, pero nunca sale a la red. Bajar el ZIP (330 MB) adentro
    del request de un usuario lo puede colgar hasta 10 min por el timeout de
    lectura, y no entra en los 512 MB de Render. La descarga real sigue
    existiendo, pero solo la dispara POST /refresh.
    """
    fecha_hoy = _hoy()

    # 1. Memoria (solo df_suc + path al parquet)
    if dia in _cache:
        df_suc, prod_path, fecha_cache = _cache[dia]
        if _cache_utilizable(dia, fecha_cache, prod_path):
            log.info(f"Cache en memoria dia {dia}" +
                     (f" (DEGRADADO, datos del {fecha_cache})" if dia in _degradado else ""))
            return df_suc, prod_path

    # 2. Disco (parquet del día de hoy)
    cache_base = os.path.join(CACHE_DIR, f"sepa_dia{dia}_{fecha_hoy}")
    suc_path  = cache_base + "_suc.parquet"
    import json as _json
    # Buscar parquets por cadena (nuevo formato)
    paths_prod_cand = {}
    for cad in CADENAS_KEYWORDS.keys():
        p = cache_base + f"_prod_{cad}.parquet"
        if os.path.exists(p):
            paths_prod_cand[cad] = p
    if os.path.exists(suc_path) and paths_prod_cand:
        try:
            pq.read_metadata(suc_path)
            for p in paths_prod_cand.values():
                pq.read_metadata(p)
        except Exception as e:
            log.warning(f"Parquet en disco dia {dia} inválido, se descargará de nuevo: {e}")
            for p in [suc_path] + list(paths_prod_cand.values()):
                try: os.remove(p)
                except FileNotFoundError: pass
        else:
            log.info(f"Cargando parquet suc dia {dia} desde disco")
            t0 = time.perf_counter()
            df_suc = pd.read_parquet(suc_path)
            log.info(f"Suc cargado en {time.perf_counter()-t0:.1f}s: {len(df_suc):,} filas")
            _cache.clear()
            prod_path = _json.dumps(paths_prod_cand)
            _cache[dia] = (df_suc, prod_path, fecha_hoy)
            _degradado.pop(dia, None)   # hay parquet de hoy: ya no estamos degradados
            # Sin esto, /api/status seguía mostrando el ultimo_error de una
            # descarga vieja aunque los datos de hoy ya estuvieran cargados.
            _registrar_exito(dia, len(df_suc))
            return df_suc, prod_path

    # 3. Descargar y procesar
    if not permitir_descarga:
        # Sin _registrar_intento: no hubo intento. Registrarlo haría que
        # /api/status contara como fallos del SEPA cada comparar que pasó
        # por acá, que es justo el error que hace ilegible ese endpoint.
        fb = _buscar_parquet_fallback(dia) if permitir_fallback else None
        if fb is None:
            raise SepaSinCache(f"sin datos del SEPA en caché para el día {dia}")
        df_suc, prod_path, fecha_fb = fb
        _cache.clear()
        _cache[dia] = (df_suc, prod_path, fecha_fb)
        _degradado[dia] = fecha_fb
        return df_suc, prod_path

    _registrar_intento(dia)
    try:
        df_suc, prod_path = _descargar_y_procesar(dia)
    except Exception as e:
        _registrar_error(dia, e)
        log.error(f"Descarga día {dia} falló: {type(e).__name__}: {e}")
        if not permitir_fallback:
            raise
        # 4. Fallback (roadmap 0.2): antes de dejar la app muerta, servir el
        #    parquet más reciente que haya en disco, marcando que es viejo.
        fb = _buscar_parquet_fallback(dia)
        if fb is None:
            raise
        df_suc, prod_path, fecha_fb = fb
        _cache.clear()
        _cache[dia] = (df_suc, prod_path, fecha_fb)
        _degradado[dia] = fecha_fb
        return df_suc, prod_path

    _registrar_exito(dia, len(df_suc))
    _degradado.pop(dia, None)
    _cache.clear()
    _cache[dia] = (df_suc, prod_path, fecha_hoy)
    return df_suc, prod_path


async def _obtener_datos(dia: int, permitir_descarga: bool = True) -> tuple:
    """
    Punto único de acceso a los datos SEPA. Garantiza que solo una descarga
    corra a la vez para un mismo día, sin importar cuántos endpoints la pidan.

    Flujo:
      1. Fast-path: ya está en _cache → retorna inmediatamente sin tomar el lock.
      2. Toma el lock (serializa todas las llamadas concurrentes).
      3. Double-checked: otro task puede haber llenado el cache mientras esperábamos.
      4. Si el día ya está descargándose (raro con el lock, pero por las dudas) → espera.
      5. Marca en progreso → corre _cargar_o_descargar en threadpool → guarda en cache.

    Con `permitir_descarga=False` no se toma el lock: no hay descarga que
    serializar, y tomarlo dejaría a un comparar esperando detrás de un
    /refresh en curso.
    """
    import asyncio

    # 1. Fast-path sin lock
    if dia in _cache:
        df_suc, prod_path, fecha_cache = _cache[dia]
        if _cache_utilizable(dia, fecha_cache, prod_path):
            return df_suc, prod_path

    if not permitir_descarga:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, lambda: _cargar_o_descargar(dia, permitir_descarga=False))

    lock = _get_lock()
    async with lock:
        # 3. Double-checked locking
        if dia in _cache:
            df_suc, prod_path, fecha_cache = _cache[dia]
            if _cache_utilizable(dia, fecha_cache, prod_path):
                return df_suc, prod_path

        if dia in _descarga_en_progreso:
            # No debería llegar acá con el lock adquirido, pero por seguridad
            raise HTTPException(503, f"Descarga del día {dia} en progreso, reintentá en unos segundos")

        _descarga_en_progreso.add(dia)
        try:
            loop = asyncio.get_event_loop()
            df_suc, prod_path = await loop.run_in_executor(None, _cargar_o_descargar, dia)
            return df_suc, prod_path
        except Exception:
            # Si falló, sacar del progreso para permitir reintentos
            _descarga_en_progreso.discard(dia)
            raise
        finally:
            _descarga_en_progreso.discard(dia)


def _filtrar_radio(df_suc: pd.DataFrame, lat: float, lon: float, radio_km: float) -> pd.DataFrame:
    """Filtra sucursales por radio Haversine (numpy puro)."""
    lat_arr = pd.to_numeric(df_suc["sucursales_latitud"],  errors="coerce").values.astype("float64")
    lon_arr = pd.to_numeric(df_suc["sucursales_longitud"], errors="coerce").values.astype("float64")
    valid = ~(np.isnan(lat_arr) | np.isnan(lon_arr))
    lv, lnv = lat_arr[valid], lon_arr[valid]
    dlat = np.radians(lv - lat); dlon = np.radians(lnv - lon)
    a    = np.sin(dlat/2)**2 + np.cos(np.radians(lat)) * np.cos(np.radians(lv)) * np.sin(dlon/2)**2
    dist = 6371.0 * 2 * np.arcsin(np.sqrt(np.clip(a, 0, 1)))
    mask = np.zeros(len(df_suc), dtype=bool)
    mask[np.where(valid)[0]] = dist <= radio_km
    return df_suc[mask]


def _buscar_precios(df_suc, prod_path, canasta, lat=None, lon=None, radio_km=5.0, provincia=None):
    """Core de búsqueda de precios. Devuelve dict {(cadena, producto): precio_min}.
    
    Lee df_prod desde disco con pushdown filter por cadena — nunca carga el parquet
    completo en RAM. Esto es la principal defensa contra OOM en Railway.
    """
    t0 = time.perf_counter()

    log.info(f"_buscar_precios: total_suc={len(df_suc)}, lat={lat}, lon={lon}, radio_km={radio_km}, provincia={provincia}")

    # Filtro geográfico sobre sucursales únicas
    if lat is not None and lon is not None:
        df_suc_filtrado = _filtrar_radio(df_suc, lat, lon, radio_km)
        log.info(f"Sucursales en radio {radio_km}km: {len(df_suc_filtrado)}")
        if df_suc_filtrado.empty:
            n_con_coord = df_suc[
                df_suc["sucursales_latitud"].notna() & df_suc["sucursales_longitud"].notna()
            ].shape[0]
            log.warning(
                f"Radio {radio_km}km vacío — {n_con_coord}/{len(df_suc)} suc tienen coords. "
                f"No se expande el radio para no mostrar sucursales de otras ciudades."
            )
            return {}
        df_suc = df_suc_filtrado
    elif provincia:
        mask = df_suc["sucursales_provincia"].astype(str).str.contains(provincia, case=False, na=False)
        df_suc = df_suc[mask]
        log.info(f"Sucursales en provincia '{provincia}': {len(df_suc)}")

    if df_suc.empty:
        return {}

    # Asignar cadena sobre sucursales filtradas
    col_rs = "comercio_razon_social"
    vals = df_suc[col_rs].dropna().unique()
    # Construir mapa razon_social -> cadena usando bandera si está disponible
    col_ban = "comercio_bandera_nombre"
    mapa = {}
    for _, row in df_suc.drop_duplicates(col_rs).iterrows():
        razon_v = str(row.get(col_rs, "") or "")
        bandera_v = str(row.get(col_ban, "") or "") if col_ban in df_suc.columns else ""
        mapa[razon_v] = asignar_cadena(razon_v, bandera_v)
    df_suc = df_suc.copy()
    df_suc["_cadena"] = df_suc[col_rs].astype(str).map(mapa)
    df_suc_cad = df_suc[df_suc["_cadena"].notna()]
    if df_suc_cad.empty:
        return {}

    cadenas_validas = list(df_suc_cad["_cadena"].unique())
    log.info(f"Leyendo productos para cadenas: {cadenas_validas}")

    # prod_path es un JSON dict {cadena: path_parquet}
    # Leer SOLO los parquets de las cadenas relevantes — RAM mínima
    import json as _json
    try:
        paths_por_cadena = _json.loads(prod_path)
    except Exception:
        log.error("prod_path no es JSON válido")
        return {}

    t_read = time.perf_counter()
    dfs = []
    for cad in cadenas_validas:
        p = paths_por_cadena.get(cad)
        if p and os.path.exists(p):
            try:
                df_c = pd.read_parquet(p, columns=["_cadena", "_desc_norm", "_precio", "productos_descripcion"])
                df_c = df_c[df_c["_precio"] > 0]
                if not df_c.empty:
                    dfs.append(df_c)
                    log.info(f"  {cad}: {len(df_c):,} productos")
            except Exception as e:
                log.warning(f"Error leyendo parquet {cad}: {e}")
        else:
            log.warning(f"Sin parquet para cadena: {cad}")

    if not dfs:
        return {}
    df_cad = pd.concat(dfs, ignore_index=True)
    del dfs
    gc.collect()
    log.info(f"Productos cargados: {len(df_cad):,} ({time.perf_counter()-t_read:.1f}s)")

    # ── DIAGNÓSTICO TEMPORAL ──────────────────────────────────────────────────
    _PROD_DIAG = ["pollo", "tomate", "jabon", "picada"]
    for _term in _PROD_DIAG:
        _mask = df_cad["_desc_norm"].str.contains(_term, na=False)
        log.warning(f"[DIAG] '{_term}' — total filas: {_mask.sum()}")
        for _cad_u in df_cad.loc[_mask, "_cadena"].unique():
            _sub = df_cad.loc[_mask & (df_cad["_cadena"] == _cad_u), "_desc_norm"]
            log.warning(f"  {_cad_u}: {len(_sub)} filas — ejemplos: {_sub.head(3).tolist()}")
    # ─────────────────────────────────────────────────────────────────────────

    df_cad["_desc_norm"] = df_cad["_desc_norm"].astype(str)

    # Pre-calcular cantidades de todas las descripciones únicas una sola vez
    _cache_cantidades: dict[str, list] = {}
    for desc in df_cad["_desc_norm"].unique():
        _cache_cantidades[desc] = _extraer_cantidades_desc(desc)

    # Búsqueda por producto
    precios = {}
    for prod in canasta:
        nombre = prod["nombre"]
        kws    = prod.get("palabras_clave", [nombre])
        marca  = prod.get("marca", "")
        cant_t = prod.get("cantidad_texto", "")

        prod_toks = tokens(nombre)
        log.info(f"[MATCH] '{nombre}' → tokens={prod_toks}")
        if not prod_toks:
            continue

        # Nivel 1: AND de todos los tokens del nombre
        mask = pd.Series(True, index=df_cad.index)
        for tok in prod_toks:
            mask &= df_cad["_desc_norm"].str.contains(re.escape(tok), na=False)
        df_match = df_cad[mask]

        # Nivel 2: AND por cada palabra_clave completa (no OR de tokens sueltos)
        if df_match.empty:
            for kw in kws:
                kw_toks = tokens(kw)
                if not kw_toks:
                    continue
                m = pd.Series(True, index=df_cad.index)
                for tok in kw_toks:
                    m &= df_cad["_desc_norm"].str.contains(re.escape(tok), na=False)
                df_match = df_cad[m]
                if not df_match.empty:
                    break

        # Nivel 3 (último recurso): OR de tokens — solo si hay 2+ tokens
        if df_match.empty and len(prod_toks) >= 2:
            mask_or = pd.Series(False, index=df_cad.index)
            for tok in prod_toks:
                mask_or |= df_cad["_desc_norm"].str.contains(re.escape(tok), na=False)
            df_match = df_cad[mask_or]

        if df_match.empty:
            continue

        # ── Selección: más barato por cadena, sin scoring de cantidad ────────
        marca         = prod.get("marca", "")
        marcas_acepta = prod.get("marcas_aceptadas", [])
        marc_toks     = tokens(marca)
        df_match      = df_match.copy()

        # Si hay lista de marcas aceptadas, filtrar estrictamente
        if marcas_acepta:
            any_match = pd.Series(False, index=df_match.index)
            for m in marcas_acepta:
                for tok in tokens(m):
                    any_match |= df_match["_desc_norm"].str.contains(re.escape(tok), na=False)
            df_match = df_match[any_match]
            if df_match.empty:
                continue

        if df_match.empty:
            continue

        def _calcular_precio_unitario(df_top: pd.DataFrame, precio_min: float) -> dict | None:
            """
            Precio por unidad de contenido del match más barato.

            La forma del dict y las etiquetas las decide `precios_vtex.precio_unitario`,
            compartida con la ruta online: tener dos tablas de escalas fue lo que
            dejó a `longitud` sin existir en ninguna de las dos.
            """
            candidatos = df_top[df_top["_precio"] == precio_min].head(5)
            for _, row in candidatos.iterrows():
                desc = row["_desc_norm"]
                desc_orig = row.get("productos_descripcion", desc)
                cantidades = _cache_cantidades.get(desc) or _extraer_cantidades_desc(desc)
                for val_base, tipo in cantidades:
                    pu = precio_unitario(precio_min, val_base, tipo, str(desc_orig))
                    if pu:
                        return pu
            return None

        def _mejor_por_cadena(grupo):
            """
            Devuelve la fila con el precio más barato del grupo (una cadena).
            Si hay marca preferida, prioriza productos que la contienen;
            si ninguno la tiene, usa todos. Filtra outliers por debajo del 40%
            de la mediana antes de elegir el mínimo.
            """
            if marc_toks:
                tiene_marca = pd.Series(False, index=grupo.index)
                for tok in marc_toks:
                    tiene_marca |= grupo["_desc_norm"].str.contains(re.escape(tok), na=False)
                candidatos = grupo[tiene_marca] if tiene_marca.any() else grupo
            else:
                candidatos = grupo

            mediana = candidatos["_precio"].median()
            candidatos = candidatos[candidatos["_precio"] >= mediana * 0.40]
            if candidatos.empty:
                return candidatos
            return candidatos.loc[[candidatos["_precio"].idxmin()]]

        top = df_match.groupby("_cadena", group_keys=False).apply(_mejor_por_cadena)

        for cadena, grp in top.groupby("_cadena"):
            if grp.empty:
                continue
            pmin = grp.iloc[0]["_precio"]
            if pd.notna(pmin) and pmin > 0:
                p_unitario = _calcular_precio_unitario(grp, pmin)
                precios[(str(cadena), nombre)] = {
                    "precio_min": float(pmin),
                    "precio_por_100u": p_unitario,
                }

    # ── Precios manuales: completan huecos que el SEPA no cubre ──────────────
    # Solo se aplican si la cadena esta en el radio (cadenas_validas) Y el
    # producto no fue encontrado en el SEPA (no sobreescribe datos reales).
    manuales = _leer_precios_manuales()
    for cadena_m, productos_m in manuales.items():
        if cadena_m not in cadenas_validas:
            continue  # cadena no esta cerca del usuario
        for nombre_m, datos_m in productos_m.items():
            key = (cadena_m, nombre_m)
            if key in precios:
                continue  # el SEPA ya tiene precio, no pisar
            precio_m = datos_m.get("precio_min", 0)
            if precio_m > 0:
                precios[key] = {
                    "precio_min": float(precio_m),
                    "precio_por_100u": None,
                    "fuente": "manual",
                    "nota": datos_m.get("nota", ""),
                }
                log.info(f"[MANUAL] {cadena_m} / {nombre_m}: ${precio_m}")
    # ─────────────────────────────────────────────────────────────────────────

    log.info(f"buscar_precios: {len(precios)} precios en {time.perf_counter()-t0:.1f}s")
    return precios


def _envases(prod: dict, entry: dict) -> float:
    """
    Cuántas veces se cobra `precio_min` en la fila (Tarea 26). La `cantidad` pedida no se
    pisa: es lo que se muestra; esto es lo que multiplica al precio. La ruta online lo
    calcula (`precios_vtex.envases_a_comprar`); una entrada que no lo trae —la ruta SEPA,
    un precio manual— se cobra `cantidad` veces, como siempre.
    """
    return entry["envases"] if "envases" in entry else prod["cantidad"]


def _en_el_total(entry: dict | None) -> dict | None:
    """
    La entrada, o None si la fila no entra al total ni al %: no hay precio, o ningún
    candidato de la cadena puede contestar lo pedido (`sin_elegible`, decisión 6 de la
    Tarea 26). Una fila `sin_elegible` sigue en `precios`, así que su `precio_por_100u`
    sigue votando en `_promedios_por_producto`.
    """
    if entry is None or entry.get("sin_elegible"):
        return None
    return entry


def _analizar(canasta, precios, promos, dia, promos_sitio_por_cadena=None, dia_hoy=None,
              cadenas=None):
    """
    Calcula totales y mejor promo por cadena.

    PRECEDENCIA DE PROMOS (roadmap 4.1)
    -----------------------------------
    Si la cadena trae promos del sitio (los `Teasers` de VTEX), ESAS mandan y
    las de `PROMOS_DEFAULT` se ignoran para esa cadena. Las hardcodeadas son un
    fallback para las cadenas de las que el sitio no dijo nada.

    El motivo: una promo cargada a mano hace meses puede estar vencida, y una
    promo vencida produce una recomendación equivocada que el usuario no puede
    detectar. El dato del sitio es de hoy por construcción.

    El reintegro del sitio se calcula solo sobre los productos que traen la
    promo, no sobre el total: un Teaser es por producto.

    Cada promo puede tener un campo 'medio' ("credito"|"debito"|"billetera"|"cualquiera").
    Solo se aplica si el medio coincide con lo que el usuario declaró tener,
    o si la promo no tiene restricción de medio ("cualquiera").

    Las promos con cuotas_sin_interes > 0 no generan reintegro directo pero
    se reportan como 'mejor_promo' si no hay descuento en pesos mayor.

    `cadenas` (22/12, 5ta vuelta): limitar el cálculo a esas cadenas. Lo usa el mejor
    día para calcular una parte de la compra en un súper sin recorrer las demás.
    """
    resultado = {}
    for cadena in (cadenas if cadenas is not None else CADENAS_KEYWORDS):
        total, n = 0.0, 0
        detalle = []
        for prod in canasta:
            entry = _en_el_total(precios.get((cadena, prod["nombre"])))
            if entry:
                p = entry["precio_min"]
                p100 = entry.get("precio_por_100u")
                envases = _envases(prod, entry)
                sub = p * envases
                total += sub; n += 1
                detalle.append({"producto": prod["nombre"], "precio_unit": p,
                                 "precio_por_100u": p100,
                                 "cantidad": prod["cantidad"], "envases": envases,
                                 "subtotal": sub, "ok": True})
            else:
                detalle.append({"producto": prod["nombre"], "precio_unit": None,
                                 "precio_por_100u": None,
                                 "cantidad": prod["cantidad"], "subtotal": 0, "ok": False})

        mejor_promo, mejor_r, mejor_cuotas = None, 0.0, 0
        for pr in promos:
            if pr.get("dias_semana") and dia not in pr["dias_semana"]:
                continue
            if pr.get("cadenas_aplica") and cadena not in pr["cadenas_aplica"]:
                continue
            # Promos de solo cuotas (sin descuento en pesos): registrar como candidato
            # pero no compiten con reintegros reales.
            cuotas = pr.get("cuotas_sin_interes", 0)
            if cuotas > 0 and pr.get("descuento_pct", 0) == 0:
                if mejor_r == 0.0 and cuotas > mejor_cuotas:
                    mejor_cuotas = cuotas
                    mejor_promo = pr["nombre"]
                continue
            if not medios_pago.descontable(pr):
                continue    # 22/12: solo en productos seleccionados (Coto MODO): no va al total
            # 22/12 (3ra vuelta): lo que la promo excluye (Carrefour: frescos) no es base.
            base = total
            if pr.get("excluye"):
                base -= sum(d["subtotal"] for d in detalle
                            if d["ok"] and _excluido(d["producto"], pr["excluye"]))
            if base < pr.get("compra_minima", 0):
                continue    # 22/12: debajo de la compra mínima la promo no aplica
            r = base * (pr["descuento_pct"] / 100)
            if pr.get("tope_reintegro", 0) > 0:
                r = min(r, pr["tope_reintegro"])
            if r > mejor_r:
                mejor_r, mejor_promo = r, pr["nombre"]
                mejor_cuotas = 0  # un reintegro real supera siempre a las cuotas

        # ── El sitio le gana a lo hardcodeado (roadmap 4.1) ──
        origen_promo = "manual" if mejor_promo else None
        banco_promo = None
        del_sitio = (promos_sitio_por_cadena or {}).get(cadena)
        if del_sitio:
            # 22/12 (3ra vuelta): una promo del sitio sin día escrito es la de hoy y no
            # cuenta para otro día (`dia_hoy`); la que dice el día, solo ese día.
            n_sitio, r_sitio, c_sitio, b_sitio = promos_sitio.reintegro_para(
                cadena, del_sitio, detalle, dia=dia, dia_hoy=dia_hoy)
            if n_sitio:
                # Pisa a la manual incluso si da menos reintegro: es el dato vigente.
                mejor_promo, mejor_r, mejor_cuotas = n_sitio, r_sitio, c_sitio
                origen_promo, banco_promo = "sitio", b_sitio

        if total > 0:
            resultado[cadena] = {
                "total_base": round(total, 2),
                "reintegro":  round(mejor_r, 2),
                "total_final": round(total - mejor_r, 2),
                "mejor_promo": mejor_promo,
                "mejor_cuotas_sin_interes": mejor_cuotas,
                # roadmap 4.1: de dónde salió la promo que se aplicó
                "origen_promo": origen_promo,
                "banco_promo": banco_promo,
                "n_encontrados": n,
                "n_total": len(canasta),
                "detalle": detalle,
            }
    return resultado


def _canasta_optima(canasta, precios):
    """
    Estrategia de compra distribuida: cada producto en el super donde cubrir lo pedido sale
    más barato. Cobra y compara como `_analizar`: precio × `_envases`, sin las filas que
    `_en_el_total` deja afuera (19/10: antes cobraba `precio_min × cantidad` y elegía por
    precio de envase).
    """
    items = []
    total_optimo = 0.0
    cadenas_usadas = {}
    for prod in canasta:
        mejor_cadena, mejor_sub, mejor_entry = None, float("inf"), None
        precios_x_cadena, subs = {}, {}
        for cadena in CADENAS_KEYWORDS:
            entry = _en_el_total(precios.get((cadena, prod["nombre"])))
            if entry:
                p = entry["precio_min"]
                precios_x_cadena[cadena] = p
                sub = p * _envases(prod, entry)
                subs[cadena] = sub
                if sub < mejor_sub:
                    mejor_sub, mejor_cadena, mejor_entry = sub, cadena, entry
        if mejor_cadena:
            total_optimo += mejor_sub
            items.append({"producto": prod["nombre"], "cantidad": prod["cantidad"],
                           "envases": _envases(prod, mejor_entry),
                           "cadena": mejor_cadena, "precio_unit": mejor_entry["precio_min"],
                           "precio_por_100u": mejor_entry.get("precio_por_100u"),
                           "subtotal": mejor_sub, "ahorro": max(subs.values()) - mejor_sub,
                           "precios_por_cadena": precios_x_cadena, "ok": True})
            cadenas_usadas.setdefault(mejor_cadena, []).append(prod["nombre"])
        else:
            items.append({"producto": prod["nombre"], "cantidad": prod["cantidad"], "envases": None,
                           "cadena": None, "precio_unit": None, "precio_por_100u": None,
                           "subtotal": 0, "ahorro": 0, "precios_por_cadena": {}, "ok": False})
    return {"items": items, "total_optimo": round(total_optimo, 2), "cadenas_usadas": cadenas_usadas}


def _comparar_con_un_solo_super(optimo: dict, resultado: dict) -> dict | None:
    """
    ¿Conviene dividir la compra? (22/12)

    El óptimo reparte cada producto en el súper más barato, SIN promos bancarias.
    Mostrado solo, no dice si vale la pena ir a varios súper: un único súper con
    la promo del usuario puede salir menos. Esto compara contra el mejor súper que
    tiene TODOS los productos que el óptimo encontró, con su `total_final` (con
    promo) de `_analizar`.

    Solo compite un súper con la misma cobertura que el óptimo: comparar contra
    uno al que le faltan productos premia al que menos tiene (el bug del ranking,
    ver el bloque de fichas). Si ninguno los tiene todos, devuelve None.

    Un súper con todos los productos del óptimo no puede tener otros (el óptimo
    ya tomó cualquier producto que alguna cadena tenga), así que su `total_base`
    es la suma de esas mismas filas y los dos totales son comparables.
    """
    n_items = sum(1 for i in optimo["items"] if i["ok"])
    if n_items == 0:
        return None
    completos = [(c, d) for c, d in resultado.items() if d["n_encontrados"] == n_items]
    if not completos:
        return None
    cadena, d = min(completos, key=lambda x: x[1]["total_final"])
    diferencia = round(d["total_final"] - optimo["total_optimo"], 2)
    return {
        "cadena": cadena,
        "total_final": d["total_final"],
        "reintegro": d["reintegro"],
        "mejor_promo": d["mejor_promo"],
        # > 0: dividir la compra ahorra esto. <= 0: conviene comprar todo en `cadena`.
        "ahorro_dividiendo": diferencia,
        "conviene_dividir": diferencia > 0 and len(optimo["cadenas_usadas"]) > 1,
    }


# 22/12 (5ta vuelta): el mejor día mira la compra más barata posible ese día, en un
# súper o repartida en hasta MAX_SUPER_POR_DIA, cada parte con la mejor promo del
# usuario en ese súper. Repartir solo gana si ahorra al menos AHORRO_MIN_DIVIDIR frente
# al mejor súper único de ese día: por menos no vale un segundo viaje.
MAX_SUPER_POR_DIA = 2
AHORRO_MIN_DIVIDIR = 1000.0


def _mejor_compra_del_dia(canasta, precios, promos, dia, promos_sitio_usables, dia_hoy,
                          max_super: int = MAX_SUPER_POR_DIA) -> dict | None:
    """
    La compra más barata posible un día dado, mirando todos los súper (22/12, 5ta vuelta).

    `canasta` son los productos que alguna cadena tiene (los `ok` del óptimo). Prueba
    cada súper solo y cada grupo de hasta `max_super` súper. Dentro de un grupo, cada
    producto arranca en el súper donde sale más barato y después se mueve de a uno si
    eso baja el total con promos: así entran la compra mínima y el tope de cada promo,
    que no son lineales. Es una búsqueda local, no exhaustiva; con listas chicas y pocos
    súper cerca alcanza.

    Devuelve el plan con `total_final`, las `partes` (un súper cada una, con sus
    productos y su promo) y `un_super`, el mejor súper único del día (None si ninguno
    tiene todo). None si ningún plan cubre todos los productos.
    """
    por_nombre = {p["nombre"]: p for p in canasta}
    nombres = list(por_nombre)
    if not nombres:
        return None

    def tiene(c, n):
        return _en_el_total(precios.get((c, n))) is not None

    def subtotal(c, n):
        e = _en_el_total(precios.get((c, n)))
        return e["precio_min"] * _envases(por_nombre[n], e)

    memo = {}

    def parte(c, grupo_nombres):
        clave = (c, frozenset(grupo_nombres))
        if clave not in memo:
            sub = [por_nombre[n] for n in nombres if n in grupo_nombres]
            d = _analizar(sub, precios, promos, dia, promos_sitio_usables,
                          dia_hoy=dia_hoy, cadenas=[c]).get(c)
            memo[clave] = d if d and d["n_encontrados"] == len(sub) else None
        return memo[clave]

    def evaluar(asign):
        por_cadena = {}
        for n, c in asign.items():
            por_cadena.setdefault(c, []).append(n)
        total, partes = 0.0, []
        for c in sorted(por_cadena):
            d = parte(c, por_cadena[c])
            if d is None:
                return None
            total += d["total_final"]
            partes.append({"cadena": c, "productos": por_cadena[c],
                           "total_base": d["total_base"], "reintegro": d["reintegro"],
                           "total_final": d["total_final"], "mejor_promo": d["mejor_promo"]})
        return round(total, 2), partes

    cadenas = [c for c in CADENAS_KEYWORDS if any(tiene(c, n) for n in nombres)]
    un_super, mejor = None, None
    for k in range(1, max_super + 1):
        for grupo in combinations(cadenas, k):
            disp = {n: [c for c in grupo if tiene(c, n)] for n in nombres}
            if any(not v for v in disp.values()):
                continue
            # Dos arranques: el más barato por producto, y "todo lo que se pueda en
            # el primero del grupo" (ayuda a llegar a una compra mínima).
            arranques = [{n: min(disp[n], key=lambda c: (subtotal(c, n), c)) for n in nombres}]
            if k > 1:
                arranques.append({n: (grupo[0] if grupo[0] in disp[n] else disp[n][0])
                                  for n in nombres})
            for asign in arranques:
                r = evaluar(asign)
                if r is None:
                    continue
                for _ in range(3):
                    mejoro = False
                    for n in nombres:
                        for c in disp[n]:
                            if c == asign[n]:
                                continue
                            prueba = {**asign, n: c}
                            rp = evaluar(prueba)
                            if rp and rp[0] < r[0] - 0.005:
                                asign, r, mejoro = prueba, rp, True
                    if not mejoro:
                        break
                total, partes = r
                if len(partes) != k:
                    continue    # quedó en menos súper: ese grupo ya se contó
                plan = {"total_final": total, "partes": partes,
                        "total_base": round(sum(p["total_base"] for p in partes), 2),
                        "reintegro": round(sum(p["reintegro"] for p in partes), 2)}
                if k == 1:
                    if un_super is None or (total, partes[0]["cadena"]) < (
                            un_super["total_final"], un_super["partes"][0]["cadena"]):
                        un_super = plan
                elif mejor is None or total < mejor["total_final"]:
                    mejor = plan

    if un_super and (mejor is None or
                     un_super["total_final"] - mejor["total_final"] < AHORRO_MIN_DIVIDIR):
        mejor = un_super
    if mejor is None:
        return None
    mejor = dict(mejor)
    mejor["un_super"] = ({"cadena": un_super["partes"][0]["cadena"],
                          "total_final": un_super["total_final"]} if un_super else None)
    return mejor


def _mejor_dia_semana(canasta, precios, promos, promos_sitio_usables, optimo,
                      desde: datetime | None = None) -> dict | None:
    """
    ¿Qué día de la semana conviene ir? (22/12, "buscar el mejor día")

    Recorre los próximos 7 días y, para cada uno, busca la compra más barata posible
    con las promos del usuario ese día, mirando todos los súper: en uno solo o
    repartida (ver `_mejor_compra_del_dia`). Usa los precios de esta misma consulta:
    los precios online son los de hoy, lo único que cambia de un día a otro son las promos.

    Cada día filtra las promos por su propia fecha: una promo que vence el 31/12 no
    cuenta para el jueves 1/1.

    Un plan tiene que cubrir todos los productos que el óptimo encontró, así un súper
    al que le faltan productos no gana por tener menos.

    Cada fila trae `cadena` (texto: "Vea" o "Vea + Día"), `cadenas` (lista), `partes`
    (qué comprar en cada uno) y `un_super` (el mejor súper único, para comparar).

    Devuelve None si el usuario no tiene promos manuales (todos los días darían lo mismo) o si
    ningún plan cubre todos los productos.
    """
    # Las promos del sitio no dependen del día: sin promos manuales, la semana es pareja.
    if not promos:
        return None
    ok = {i["producto"] for i in optimo["items"] if i["ok"]}
    canasta_ok = [p for p in canasta if p["nombre"] in ok]
    if not canasta_ok:
        return None
    desde = desde or _ahora()
    cargadas_hasta = _estado_promos(desde.strftime("%Y-%m-%d"))["cargadas_hasta"]
    dias = []
    for i in range(7):
        fecha = desde + timedelta(days=i)
        dia = fecha.weekday()
        fila = {"dia": dia, "fecha": fecha.strftime("%d/%m"), "en_dias": i, "cadena": None}
        # 22/12 (3ra vuelta): un feriado en que cierran los súper no es opción.
        if _cerrado(fecha):
            fila["cerrado"] = _cerrado(fecha)
            dias.append(fila)
            continue
        if cargadas_hasta and fecha.strftime("%Y-%m-%d") > cargadas_hasta:
            fila["sin_promos_cargadas"] = True
        promos_dia = _promos_vigentes(promos, fecha.strftime("%Y-%m-%d"))
        plan = _mejor_compra_del_dia(canasta_ok, precios, promos_dia, dia,
                                     promos_sitio_usables, dia_hoy=desde.weekday())
        if plan:
            cadenas = [p["cadena"] for p in plan["partes"]]
            fila.update({
                "cadena": " + ".join(cadenas),
                "cadenas": cadenas,
                "partes": plan["partes"],
                "total_base": plan["total_base"],
                "reintegro": plan["reintegro"],
                "total_final": plan["total_final"],
                "mejor_promo": " y ".join(p["mejor_promo"] for p in plan["partes"]
                                          if p["mejor_promo"]) or None,
                "un_super": plan["un_super"],
            })
        dias.append(fila)
    validos = [f for f in dias if f["cadena"]]
    if not validos:
        return None
    # A igual total gana el día más cercano.
    mejor = min(validos, key=lambda f: (f["total_final"], f["en_dias"]))
    hoy = dias[0] if dias[0]["cadena"] else None
    return {
        "dias": dias,
        "mejor": mejor,
        # > 0: esperar a `mejor` ahorra esto frente a la compra más barata de hoy.
        "ahorro_vs_hoy": round(hoy["total_final"] - mejor["total_final"], 2) if hoy else None,
        "max_super": MAX_SUPER_POR_DIA,
    }


def _elegir_dia(mejor_dia: dict | None, desde: datetime | None = None) -> dict | None:
    """
    22/12 (4ta vuelta): para "voy cualquier día", el día que conviene.

    Es el `mejor` de `_mejor_dia_semana` con su fecha completa, así `comparar` puede
    volver a calcular los totales con las promos vigentes ese día. None si no hay
    mejor día (sin promos del usuario o ningún súper con toda la lista): ahí se
    compara hoy, que da lo mismo que cualquier otro día.
    """
    if not mejor_dia or not mejor_dia.get("mejor"):
        return None
    m = mejor_dia["mejor"]
    desde = desde or _ahora()
    fecha = desde + timedelta(days=m["en_dias"])
    return {
        "dia": m["dia"],
        "fecha": m["fecha"],
        "fecha_iso": fecha.strftime("%Y-%m-%d"),
        "en_dias": m["en_dias"],
        "cadena": m["cadena"],
        "cadenas": m.get("cadenas") or [m["cadena"]],
        "partes": m.get("partes"),
        "total_final": m["total_final"],
        "ahorro_vs_hoy": mejor_dia.get("ahorro_vs_hoy"),
    }


# ─────────────────────────────────────────────
#  FICHAS POR SUPERMERCADO — el reemplazo del ranking
#  (Bloque A paso 3 · claude/BLOQUE-A-PASO-3-FICHAS.md)
# ─────────────────────────────────────────────
#
# El ranking ordenaba canastas incomparables y no lo decía: una cadena con 3 de 6
# productos encabezaba como "la más barata" ($11.189) y otra con 4 de 6 quedaba
# última ($18.121), porque un producto no encontrado suma 0 al total. El orden
# premiaba a la cadena que MENOS tenía.
#
# El reemplazo no es otro orden: es un RATIO contra el promedio de mercado.
# Numerador y denominador recorren el mismo conjunto de filas, así que el número
# no crece con la cobertura. Si alguien lo convierte en una suma, vuelve el bug —
# por eso `test_fichas.py` tiene dos tests dedicados a impedirlo.


def _sin_ninguna_cadena(canasta: list, precios: dict) -> list[str]:
    """
    Productos que NINGUNA cadena tiene.

    Salen del divisor de cobertura: si tahini no lo tiene nadie, no es mérito ni
    demérito de ninguna cadena. Van a un aviso aparte.

    ✏️ Tarea 26: "tener" es tener un representante que entra al total. Una entrada
    `sin_elegible` no cuenta: su fila se muestra como faltante.
    """
    con_precio = {prod for (_, prod), entry in precios.items() if _en_el_total(entry)}
    return [p["nombre"] for p in canasta if p["nombre"] not in con_precio]


def _motivo_sin_ninguna(canasta: list, precios: dict) -> dict[str, dict]:
    """
    Por qué cada producto de `_sin_ninguna_cadena` no entra en ninguna ficha (Tarea 26, paso d).
    El aviso decía "ninguna cadena lo tiene" para los tres casos, y solo el primero es eso:

      nadie_lo_tiene    ninguna cadena devolvió un representante.
      ninguna_contesta  alguna lo tiene, pero ningún candidato contesta lo pedido: todas las
                        entradas son `sin_elegible` (el tomate por kilo cuando se pidieron latas).
      pedido_ilegible   ídem, porque el pedido declara contenido y no se puede leer ("1,5 ml",
                        regla del paso a2): no es que no lo vendan, es que no se sabe qué se pidió.

    Viaja con la cantidad y la unidad pedidas, para que el aviso pueda nombrar lo que no se leyó.
    La ruta SEPA no marca `sin_elegible`: ahí todo lo de `_sin_ninguna_cadena` es `nadie_lo_tiene`.
    """
    con_representante = {prod for (_c, prod) in precios}
    nadie = set(_sin_ninguna_cadena(canasta, precios))
    motivos = {}
    for p in canasta:
        nombre = p["nombre"]
        if nombre not in nadie:
            continue
        if nombre not in con_representante:
            motivo = "nadie_lo_tiene"
        elif _pide_contenido(p) and _pedido(p, _extraer_cantidades_desc) is None:
            motivo = "pedido_ilegible"
        else:
            motivo = "ninguna_contesta"
        motivos[nombre] = {"motivo": motivo, "cantidad": p.get("cantidad"), "unidad": p.get("unidad")}
    return motivos


def _promedios_por_producto(canasta: list, precios: dict) -> dict:
    """
    Referencia de mercado por producto, en precio por unidad de contenido.

    El estimador es la MEDIANA, no la media. Medido sobre las 5 fixtures
    (Tarea 16): dentro de UNA misma cadena, los candidatos que pasan
    `UMBRAL_MATCH` difieren hasta 9,78x en precio por unidad — un representante
    mal matcheado no es raro, es frecuente. Con n de 2 a 5, una media se va con
    ese outlier y ninguna cadena se parece al número resultante.

    Se usa `precio_base` —el comparable—, NUNCA el precio del envase ni `valor`
    (el presentable). Promediar envases haría que un pack de 320 m infle la base
    y todas las cadenas aparezcan ahorrando.

    Solo se promedian representantes con la MISMA `unidad_base`: si en una cadena
    el papel higiénico parseó como metros y en otra como unidades, no son
    promediables. Gana el grupo con más cadenas; ante empate, el menor
    alfabéticamente — determinismo, no criterio. Es la misma familia de falla que
    `NO_SUPERMERCADO` y el vocabulario de unidades: si la regla no se escribe, se
    arma sola con la cadena que más productos tenga.

    `n_cadenas` viaja siempre: un promedio de dos no es "el mercado".
    """
    out: dict[str, dict] = {}
    for prod in canasta:
        nombre = prod["nombre"]
        por_unidad: dict[str, list[float]] = {}
        for (_cadena, producto), entry in precios.items():
            if producto != nombre:
                continue
            pu = entry.get("precio_por_100u")
            if not pu:
                continue
            base, unidad = pu.get("precio_base"), pu.get("unidad_base")
            if not unidad or base is None or base <= 0:
                continue
            por_unidad.setdefault(unidad, []).append(float(base))
        if not por_unidad:
            continue
        unidad = min(por_unidad, key=lambda u: (-len(por_unidad[u]), u))
        valores = sorted(por_unidad[unidad])
        n = len(valores)
        medio = (valores[n // 2] if n % 2
                 else (valores[n // 2 - 1] + valores[n // 2]) / 2)
        out[nombre] = {
            "precio_base": round(medio, 6),
            "unidad_base": unidad,
            "n_cadenas": n,
            # Explícito para que nadie lo lea como media dentro de seis meses.
            "estimador": "mediana",
        }
    return out


def _estado_fila(entry: dict | None, promedio: dict | None) -> str:
    """
    Por qué una fila no muestra porcentaje. Los cinco casos que antes se veían
    todos igual —un guion, un cero, o nada— y eran indistinguibles entre sí.
    """
    if entry is None:
        return "faltante"
    pu = entry.get("precio_por_100u")
    if not pu:
        return "manual" if entry.get("fuente") == "manual" else "sin_metrica"
    if promedio is None:
        return "sin_metrica"
    if pu.get("unidad_base") != promedio["unidad_base"]:
        return "unidad_distinta"
    if promedio["n_cadenas"] < 2:
        # El promedio sería la propia cadena y el delta daría 0,0% por
        # construcción: un cero que se lee como "está justo en el promedio".
        return "unico"
    return "ok"


def _fichas(canasta: list, precios: dict, resultado: dict, promedios: dict,
            cadenas: list, promos_sitio_por_cadena: dict | None = None) -> list[dict]:
    """
    Una ficha por cadena, ordenadas por cobertura y después alfabético.

    El orden no afirma nada: no hay podio ni "más barato". Lo que compara es el
    `delta_pct` fila por fila, que es el nivel donde la comparación es válida.
    """
    tiene: dict[str, list[str]] = {}
    for (cadena, producto), entry in precios.items():
        if _en_el_total(entry):
            tiene.setdefault(producto, []).append(cadena)

    nadie = set(_sin_ninguna_cadena(canasta, precios))
    comparables = [p for p in canasta if p["nombre"] not in nadie]

    fichas = []
    for cadena in cadenas:
        d = resultado.get(cadena)
        detalle_out, faltantes, no_contestan = [], [], []
        pagado = esperado = 0.0
        filas_con_promedio = []

        for prod in comparables:
            nombre = prod["nombre"]
            crudo = precios.get((cadena, nombre))
            entry = _en_el_total(crudo)
            promedio = promedios.get(nombre)
            # La cadena tiene representante, pero ningún candidato contesta lo pedido (decisión 6
            # de la Tarea 26): no es "no lo tiene". Lo que lo distingue es la marca `sin_elegible`
            # de abajo, no el `estado`, que sigue en `faltante` A PROPÓSITO (Tarea 26, paso d): un
            # frontend de antes de (d) —una pestaña abierta— no conoce otro estado y pintaba la
            # fila como normal, "2 × $0 … $0". Pasarlo a "sin_elegible" queda para la limpieza
            # posterior a la Tarea 14; el frontend de (d) ya acepta los dos.
            sin_elegible = crudo is not None and entry is None
            estado = _estado_fila(entry, promedio)
            envases = _envases(prod, entry) if entry else None

            fila = {
                "producto": nombre,
                "estado": estado,
                # Lo pedido, para mostrar. Lo que se cobra son `envases` (Tarea 26).
                "cantidad": prod["cantidad"],
                "envases": envases,
                "precio_unit": entry["precio_min"] if entry else None,
                "subtotal": (entry["precio_min"] * envases) if entry else 0,
                "ok": entry is not None,
                "precio_por_100u": entry.get("precio_por_100u") if entry else None,
                "promedio": promedio,
                "delta_pct": None,
            }
            if sin_elegible:
                # Queda fuera del total, del % y de `n_disponibles`; el representante de siempre
                # viaja aparte (su título dice qué vende la cadena) y sigue votando en la mediana.
                # La marca se conserva para quien lea respuestas de antes del paso (d).
                fila["sin_elegible"] = True
                fila["descartado"] = {"precio_unit": crudo["precio_min"],
                                      "precio_por_100u": crudo.get("precio_por_100u")}
            if estado == "faltante":
                # "Le falta" solo lo que la cadena no tiene; lo que tiene pero no contesta lo
                # pedido va aparte (paso d). En los dos, saber quién sí lo tiene es accionable.
                (no_contestan if sin_elegible else faltantes).append(nombre)
                fila["tambien_en"] = sorted(tiene.get(nombre, []))
            elif estado == "ok":
                pu = entry["precio_por_100u"]
                # `esp` y `subtotal` multiplican por los mismos `envases` y los dos llevan el
                # contenido del envase: el Δ% de la fila es el cociente de precios por
                # unidad y no depende de cuántos envases haga falta comprar.
                esp = promedio["precio_base"] * pu["cantidad_base"] * envases
                if esp > 0:
                    fila["delta_pct"] = round(fila["subtotal"] / esp * 100 - 100, 1)
                    pagado += fila["subtotal"]
                    esperado += esp
                    filas_con_promedio.append(fila)
            detalle_out.append(fila)

        # El reintegro se acota a las filas con promedio: si no, se resta un
        # reintegro calculado sobre TODA la canasta de un numerador parcial, y el
        # descuento sale inflado. La plata que muestra la ficha sigue siendo la real.
        r_total = float(d["reintegro"]) if d else 0.0
        total_envase = float(d["total_base"]) if d else 0.0
        r_acotado = 0.0
        if r_total > 0 and filas_con_promedio:
            if d.get("origen_promo") == "sitio" and promos_sitio_por_cadena:
                # `reintegro_para` ya acota por producto: exacto, no proporcional.
                # Solo la promo que eligió `_analizar` (ya filtrada por día).
                la_elegida = [p for p in promos_sitio_por_cadena.get(cadena) or []
                              if p.nombre == d.get("mejor_promo")]
                _n, r_acotado, _c, _b = promos_sitio.reintegro_para(
                    cadena, la_elegida, filas_con_promedio)
            elif total_envase > 0:
                # Promo bancaria de cadena: se aplica parejo a toda la compra, así
                # que la parte atribuible a las filas comparables es proporcional.
                r_acotado = r_total * (pagado / total_envase)

        if esperado > 0:
            delta_sin = round(pagado / esperado * 100 - 100, 1)
            delta_fin = round((pagado - r_acotado) / esperado * 100 - 100, 1)
        else:
            # None, nunca 0.0: un cero se lee como "exactamente en el promedio",
            # que es lo contrario de "no tengo con qué compararlo".
            delta_sin = delta_fin = None

        fichas.append({
            "cadena": cadena,
            "n_disponibles": d["n_encontrados"] if d else 0,
            "n_comparables": len(comparables),
            "faltantes": faltantes,
            "no_contestan": no_contestan,        # Tarea 26 (d): la vende, pero no contesta lo pedido
            "total_envase": round(total_envase, 2),
            "reintegro": round(r_total, 2),
            "total_final": float(d["total_final"]) if d else 0.0,
            "promo": ({"label": d["mejor_promo"], "origen": d["origen_promo"],
                       "banco": d["banco_promo"],
                       "cuotas_sin_interes": d["mejor_cuotas_sin_interes"]}
                      if d and d["mejor_promo"] else None),
            "n_con_promedio": len(filas_con_promedio),
            "total_a_promedio": round(esperado, 2),
            "delta_pct_sin_promo": delta_sin,
            "delta_pct_final": delta_fin,
            "detalle": detalle_out,
        })

    fichas.sort(key=lambda f: (-f["n_disponibles"], f["cadena"]))
    return fichas


# ─────────────────────────────────────────────
#  MODELOS PYDANTIC
# ─────────────────────────────────────────────

class ProductoItem(BaseModel):
    nombre: str
    cantidad: float = 1.0
    unidad: str = "unidad"
    categoria: str = ""
    palabras_clave: list[str] = []
    marca: str = ""
    marcas_aceptadas: list[str] = []
    cantidad_texto: str = ""
    cantidad_pack: Optional[int] = None  # para packs: cuántas unidades internas (ej: 12 para "huevos x12")
    ean: str = ""                        # 22/12: código de barras escaneado; si una cadena lo tiene, gana

class PromoItem(BaseModel):
    nombre: str
    banco: str
    medio: str = "cualquiera"   # "credito" | "debito" | "billetera" | "cualquiera"
    descuento_pct: float
    tope_reintegro: float = 0.0
    cadenas_aplica: list[str] = []
    dias_semana: list[int] = []
    cuotas_sin_interes: int = 0  # 0 = no aplica cuotas
    compra_minima: float = 0.0   # 22/12: debajo de este total no aplica

class TarjetaUsuario(BaseModel):
    tipo: str               # "debito" | "credito" | "prepaga"
    marca: str = ""         # "visa" | "mastercard" | "amex" | "cabal" | "maestro" | "" (no la dijo)

class BancoSeleccionado(BaseModel):
    banco_id: str           # coincide con BANCOS_CATALOGO[*].id
    medios: list[str] = []  # ["credito"], ["debito"], ["cuenta"] ("billetera" = "cuenta")
    tarjetas: list[TarjetaUsuario] = []   # 22/12: tipo y marca de cada tarjeta (medios_pago.py)
    usa_modo: bool = True   # 22/12: en False no se le ofrecen las promos de MODO

class ComparacionRequest(BaseModel):
    lat: Optional[float] = None
    lon: Optional[float] = None
    radio_km: float = 5.0
    provincia: Optional[str] = None
    dia: Optional[int] = None   # None = día actual
    canasta: list[ProductoItem] = []
    promos: list[PromoItem] = []
    # Nuevo: bancos seleccionados por el usuario en la pantalla de promos.
    # Si se envía esta lista, se ignora `promos` y se filtra PROMOS_DEFAULT
    # para incluir solo las promos del banco+medio declarado.
    # Si está vacío y `promos` también está vacío → sin promos (el usuario omitió el paso).
    bancos_seleccionados: list[BancoSeleccionado] = []
    # 22/12 (4ta vuelta): "voy cualquier día". La app elige el día de la semana en que
    # la lista sale más barata con los bancos del usuario y compara ese día.
    cualquier_dia: bool = False


# ─────────────────────────────────────────────
#  LIFESPAN — precarga del día actual al arrancar
# ─────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Startup rapido sin precarga SEPA")
    yield


# ─────────────────────────────────────────────
#  APP
# ─────────────────────────────────────────────

app = FastAPI(title="Comparador SEPA", version="1.0", lifespan=lifespan)

# 22/12 (topes): la API solo acepta pedidos del navegador desde la app (y sus vistas
# previas de Vercel) o desde la PC en desarrollo. No frena a un script que llame
# directo; para eso están los límites de `limites.py`. CORS_ORIGENES (separadas por
# coma) agrega orígenes sin tocar el código.
CORS_ORIGENES = [
    "https://superahorro.vercel.app",
    "http://localhost:5173",
    "http://localhost:4173",
] + [o.strip() for o in os.environ.get("CORS_ORIGENES", "").split(",") if o.strip()]
CORS_REGEX_PREVIEWS = r"https://(superahorro|sepa-frontend)-[a-z0-9-]+\.vercel\.app"

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGENES,
    allow_origin_regex=CORS_REGEX_PREVIEWS,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


@app.get("/")
def root():
    return {"status": "ok", "mensaje": "Comparador SEPA API"}


def _bg_descargar(dia: int):
    """
    Wrapper síncrono para BackgroundTasks de FastAPI.
    BackgroundTasks corre en un threadpool separado, no en el event loop,
    por lo que usamos _cargar_o_descargar (sync) directamente en lugar de
    asyncio.create_task (que se pierde silenciosamente si no hay event loop activo).
    """
    log.info(f"[BG] Iniciando descarga día {dia} "
             f"(hasta {SEPA_MAX_REINTENTOS} intentos, backoff base {SEPA_BACKOFF_BASE_S}s)")
    _descarga_en_progreso.add(dia)
    try:
        ultimo_exc: Optional[Exception] = None

        for intento in range(1, SEPA_MAX_REINTENTOS + 1):
            try:
                # permitir_fallback=False: cada intento tiene que ser una descarga
                # real, si no el primer fallo devolvería datos viejos y cortaría
                # el ciclo de reintentos.
                df_suc, prod_path = _cargar_o_descargar(dia, permitir_fallback=False)
                _cache[dia] = (df_suc, prod_path, _hoy())
                log.info(f"[BG] Descarga día {dia} OK en intento "
                         f"{intento}/{SEPA_MAX_REINTENTOS} — {len(df_suc):,} sucursales")
                return
            except Exception as e:
                ultimo_exc = e
                log.error(f"[BG] Intento {intento}/{SEPA_MAX_REINTENTOS} falló para día {dia}: "
                          f"{type(e).__name__}: {e}",
                          exc_info=(intento == SEPA_MAX_REINTENTOS))
                if intento < SEPA_MAX_REINTENTOS:
                    espera = SEPA_BACKOFF_BASE_S * (2 ** (intento - 1))   # 30, 60, 120...
                    _estado_descarga.setdefault(dia, {})["proximo_reintento"] = (
                        _ahora() + timedelta(seconds=espera)
                    ).isoformat(timespec="seconds")
                    log.warning(f"[BG] Reintentando día {dia} en {espera}s")
                    # Seguro: BackgroundTasks corre en threadpool, no en el event loop.
                    time.sleep(espera)

        _estado_descarga.setdefault(dia, {}).pop("proximo_reintento", None)

        # Reintentos agotados → recién ahora, datos viejos (roadmap 0.2)
        log.error(f"[BG] Agotados {SEPA_MAX_REINTENTOS} intentos para día {dia}. "
                  f"Buscando parquet de fallback.")
        fb = _buscar_parquet_fallback(dia)
        if fb is None:
            log.error(f"[BG] Sin fallback disponible: el día {dia} queda SIN DATOS. "
                      f"Último error: {type(ultimo_exc).__name__}: {ultimo_exc}")
            return
        df_suc, prod_path, fecha_fb = fb
        _cache.clear()
        _cache[dia] = (df_suc, prod_path, fecha_fb)
        _degradado[dia] = fecha_fb
        log.warning(f"[BG] Día {dia} en MODO DEGRADADO con datos del {fecha_fb} — "
                    f"{len(df_suc):,} sucursales")
    finally:
        _descarga_en_progreso.discard(dia)

# ── Rutas de administración (roadmap T.1) ─────────────────────────────────────
# Las rutas que escriben, borran o disparan descargas pesadas piden el header
# X-Admin-Token con el valor de la variable de entorno ADMIN_TOKEN.
# Si ADMIN_TOKEN no está configurada, quedan cerradas para todos (503):
# preferimos que no ande a que quede abierta.
def requiere_admin(x_admin_token: str | None = Header(default=None)):
    esperado = os.environ.get("ADMIN_TOKEN", "")
    if not esperado:
        raise HTTPException(503, "Ruta de administración deshabilitada: falta ADMIN_TOKEN en el servidor")
    if not x_admin_token or not secrets.compare_digest(
        x_admin_token.encode("utf-8"), esperado.encode("utf-8")
    ):
        raise HTTPException(401, "Falta o es incorrecta la clave de administrador (header X-Admin-Token)")


SOLO_ADMIN = [Depends(requiere_admin)]

@app.post("/refresh", dependencies=SOLO_ADMIN)
async def refresh_sepa(background_tasks: BackgroundTasks):
    dia_hoy = _ahora().weekday()

    # Si ya hay una descarga activa para hoy, no lanzar otra
    if dia_hoy in _descarga_en_progreso:
        return {"status": "en_progreso", "message": f"Descarga ya en curso para día {dia_hoy}"}

    # Invalidar cache en memoria
    _cache.pop(dia_hoy, None)
    # Un refresh manual fuerza descarga real: salimos del modo degradado para
    # que _cache_utilizable no siga aceptando el parquet viejo.
    _degradado.pop(dia_hoy, None)

    # Limpiar parquets del día de hoy en disco para forzar re-descarga limpia.
    # Esto elimina parquets viejos (ej: generados con float32) que podrían quedar
    # en /tmp de deployments anteriores y causar precios incorrectos.
    fecha_hoy = _ahora().strftime("%Y-%m-%d")
    cache_base = os.path.join(CACHE_DIR, f"sepa_dia{dia_hoy}_{fecha_hoy}")
    archivos_a_borrar = [cache_base + "_suc.parquet"]
    for cad in CADENAS_KEYWORDS.keys():
        archivos_a_borrar.append(cache_base + f"_prod_{cad}.parquet")
    borrados = []
    for p in archivos_a_borrar:
        try:
            os.remove(p)
            borrados.append(os.path.basename(p))
        except FileNotFoundError:
            pass
    if borrados:
        log.info(f"/refresh: eliminados {len(borrados)} parquets del día {dia_hoy}: {borrados}")

    background_tasks.add_task(_bg_descargar, dia_hoy)

    return {
        "status": "ok",
        "message": f"Descarga iniciada para día {dia_hoy}. Monitoreá con GET /api/status cada 30s.",
        "parquets_eliminados": borrados,
    }


@app.get("/api/canasta/default")
def get_canasta_default():
    return {"canasta": CANASTA_DEFAULT, "promos": _promos_vigentes(PROMOS_DEFAULT)}



@app.get("/api/bancos")
def get_bancos(cadenas: str = ""):
    """
    Devuelve el catálogo de bancos/billeteras con sus promos vigentes (ver PROMOS_DEFAULT).
    Parámetro opcional `cadenas` (lista separada por coma): si se provee, filtra
    solo los bancos que tienen al menos una promo para alguna de esas cadenas.

    Ejemplo: /api/bancos?cadenas=Jumbo,Coto,Carrefour

    Cada banco incluye:
      - id, label, medios ("debito"|"credito"|"cuenta"), marcas, modo, nota
      - cadenas_principales: cadenas donde aplica alguna promo
      - promos_hoy: promos del banco activas para el día actual (dia_semana actual)
    """
    dia_hoy = _ahora().weekday()
    cadenas_filtro = {c.strip() for c in cadenas.split(",") if c.strip()} if cadenas else set()

    resultado = []
    def _resumen(p):
        return {
            "nombre": p["nombre"],
            "banco": p.get("banco"),
            "descuento_pct": p["descuento_pct"],
            "tope_reintegro": p.get("tope_reintegro", 0),
            "cadenas_aplica": p.get("cadenas_aplica", []),
            "dias_semana": p.get("dias_semana", []),
            "medio": p.get("medio", "cualquiera"),
            # 22/12: con qué medios y marcas vale, cómo se paga y la letra chica
            "medios": medios_pago.medios_de(p),
            "marcas": p.get("marcas", []),
            "via": p.get("via"),
            "letra_chica": p.get("letra_chica", ""),
            "solo_productos_seleccionados": bool(p.get("solo_productos_seleccionados")),
            "cuotas_sin_interes": p.get("cuotas_sin_interes", 0),
            "compra_minima": p.get("compra_minima", 0),
            "vigente_desde": p.get("vigente_desde"),
            "vigente_hasta": p.get("vigente_hasta"),
        }

    # Vencidas afuera; las que empiezan más adelante (sáb 26/12) se muestran con su fecha.
    no_vencidas = [p for p in PROMOS_DEFAULT
                   if not p.get("vigente_hasta") or p["vigente_hasta"] >= _hoy()]
    de_hoy = {id(p) for p in _promos_vigentes(no_vencidas)}

    resultado = []
    for banco in BANCOS_CATALOGO:
        bid = banco["id"]
        # 22/12: las propias del banco y las de MODO, si está adherido.
        del_banco = medios_pago.promos_del_banco(no_vencidas, bid)
        todas_promos = [_resumen(p) for p in del_banco]
        promos_hoy = [_resumen(p) for p in del_banco
                      if id(p) in de_hoy
                      and (not p.get("dias_semana") or dia_hoy in p["dias_semana"])]

        # Filtrar por cadenas si se solicitó
        if cadenas_filtro:
            cadenas_banco = set(banco.get("cadenas_principales", []))
            if not cadenas_banco.intersection(cadenas_filtro):
                continue

        resultado.append({
            **banco,
            "es_billetera": banco.get("es_billetera", "billetera" in banco.get("medios", [])),
            "promos_hoy": promos_hoy,
            "todas_promos": todas_promos,
            "tiene_promo_hoy": len(promos_hoy) > 0,
        })

    return {"bancos": resultado, "dia_hoy": dia_hoy, "promos_estado": _estado_promos()}


@app.get("/api/cadenas")
def get_cadenas():
    return {"cadenas": list(CADENAS_KEYWORDS.keys())}


@app.get("/api/dias")
def get_dias():
    """Devuelve los próximos 7 días con nombre, fecha y número de día SEPA (0=lunes)."""
    from datetime import timedelta
    NOMBRES = ["Lunes","Martes","Miércoles","Jueves","Viernes","Sábado","Domingo"]
    hoy = _ahora()
    dias = []
    for i in range(7):
        d = hoy + timedelta(days=i)
        dia_num = d.weekday()
        cerrado = _cerrado(d)
        promos_dia = [] if cerrado else [
            p["nombre"] for p in _promos_vigentes(PROMOS_DEFAULT, d.strftime("%Y-%m-%d"))
            if not p.get("dias_semana") or dia_num in p["dias_semana"]]
        dias.append({
            "dia": dia_num,
            "label": ("Hoy · " if i == 0 else "Mañana · " if i == 1 else "") + NOMBRES[dia_num],
            "fecha": d.strftime("%d/%m"),
            "promos": promos_dia,
            "cerrado": cerrado,   # 22/12: "Navidad", "Año Nuevo"... o None
        })
    return {"dias": dias, "promos_estado": _estado_promos()}


@app.get("/api/precios-manuales")
def get_precios_manuales():
    """Devuelve todos los precios manuales cargados."""
    return {"precios_manuales": _leer_precios_manuales(), "path": PRECIOS_MANUALES_PATH}


class PrecioManualItem(BaseModel):
    cadena: str
    producto: str
    precio_min: float
    nota: str = ""


@app.post("/api/precios-manuales", dependencies=SOLO_ADMIN)
def upsert_precio_manual(item: PrecioManualItem):
    """
    Agrega o actualiza un precio manual para una cadena/producto.
    El SEPA siempre tiene prioridad: el precio manual solo se usa
    cuando el SEPA no reporta ese producto para esa cadena.
    """
    if item.cadena not in CADENAS_KEYWORDS:
        raise HTTPException(400, f"Cadena desconocida: {item.cadena}. Validas: {list(CADENAS_KEYWORDS.keys())}")
    if item.precio_min <= 0:
        raise HTTPException(400, "precio_min debe ser mayor a 0")
    data = _leer_precios_manuales()
    data.setdefault(item.cadena, {})[item.producto] = {
        "precio_min": item.precio_min,
        "nota": item.nota,
        "actualizado": _ahora().strftime("%Y-%m-%d %H:%M"),
    }
    _guardar_precios_manuales(data)
    log.info(f"[MANUAL] Guardado: {item.cadena} / {item.producto} = ${item.precio_min}")
    return {"ok": True, "guardado": {item.cadena: {item.producto: data[item.cadena][item.producto]}}}


@app.delete("/api/precios-manuales", dependencies=SOLO_ADMIN)
def delete_precio_manual(cadena: str, producto: str):
    """Elimina un precio manual especifico."""
    data = _leer_precios_manuales()
    if cadena not in data or producto not in data.get(cadena, {}):
        raise HTTPException(404, f"No existe precio manual para {cadena} / {producto}")
    del data[cadena][producto]
    if not data[cadena]:
        del data[cadena]
    _guardar_precios_manuales(data)
    return {"ok": True, "eliminado": f"{cadena} / {producto}"}


@app.get("/api/status")
def get_status():
    dia_hoy = _ahora().weekday()
    dias_en_cache = []
    for dia, (_, prod_path, fecha) in _cache.items():
        dias_en_cache.append({
            "dia": dia,
            "fecha": fecha,
            "listo": _prod_path_valido(prod_path),
            "degradado": dia in _degradado,
        })
    listo_hoy   = any(d["dia"] == dia_hoy and d["listo"] for d in dias_en_cache)
    en_progreso = dia_hoy in _descarga_en_progreso

    est         = _estado_descarga.get(dia_hoy, {})
    degradado   = dia_hoy in _degradado
    fecha_datos = _cache.get(dia_hoy, (None, None, None))[2]

    if degradado:
        origen = "cache_viejo"
    elif listo_hoy:
        origen = "sepa_hoy"
    else:
        origen = None

    return {
        # ── claves existentes: el frontend las usa para el banner de caché ──
        "cache": dias_en_cache,
        "cache_dir": CACHE_DIR,
        "dia_hoy": dia_hoy,
        "listo": listo_hoy,
        "en_progreso": en_progreso,
        # ── roadmap 0.3: por qué NO está listo ──
        "ultimo_intento": est.get("ultimo_intento"),
        "ultimo_error": est.get("ultimo_error"),
        "ultimo_error_ts": est.get("ultimo_error_ts"),
        "intentos_fallidos": est.get("intentos_fallidos", 0),
        "ultimo_exito": est.get("ultimo_exito"),
        "proximo_reintento": est.get("proximo_reintento"),
        "max_reintentos": SEPA_MAX_REINTENTOS,
        # ── roadmap 0.2: qué datos estamos sirviendo ──
        "datos_degradados": degradado,
        "fecha_datos": fecha_datos,
        "origen": origen,
        "aviso_datos": _aviso_datos(dia_hoy),
        # ── roadmap 4.2: fuente de precios y catálogo geográfico ──
        "fuente_precios": FUENTE_PRECIOS,
        "cadenas_online": sorted(FuenteCompuesta(FuenteVTEX(), FuenteCoto()).cadenas_soportadas()),
        "catalogo_sucursales": sucursales.resumen(),
        # ── Tarea 27: qué commit tiene desplegado Render ──
        "render_git_commit": os.environ.get("RENDER_GIT_COMMIT"),
        "render_git_branch": os.environ.get("RENDER_GIT_BRANCH"),
    }


def _agrupar_en_canonicos(descripciones: list[str], umbral: float = 0.70) -> list[dict]:
    """
    Agrupa descripciones del SEPA por similitud de tokens y devuelve
    una lista de {"nombre": str, "variantes": int} ordenada por variantes desc.

    Algoritmo O(n²) liviano — solo se llama sobre los top ~200 resultados
    del scan, nunca sobre el dataset completo.

    Nombre canónico = tokens que aparecen en ≥ umbral de las descripciones
    del grupo, unidos con espacio. Si queda vacío, usa la descripción más corta.
    """
    # Pre-tokenizar (tokens semánticos, sin cantidades ni stopwords)
    tok_sets: list[set] = [tokens(d) for d in descripciones]

    grupos: list[list[int]] = []   # lista de índices por grupo
    asignado = [False] * len(descripciones)

    for i in range(len(descripciones)):
        if asignado[i]:
            continue
        grupo = [i]
        asignado[i] = True
        for j in range(i + 1, len(descripciones)):
            if asignado[j]:
                continue
            a, b = tok_sets[i], tok_sets[j]
            if not a or not b:
                continue
            overlap = len(a & b) / min(len(a), len(b))
            if overlap >= umbral:
                grupo.append(j)
                asignado[j] = True
        grupos.append(grupo)

    resultado = []
    for grupo in grupos:
        # Tokens que aparecen en ≥ umbral de los miembros del grupo
        n = len(grupo)
        conteo_tok: dict[str, int] = {}
        for idx in grupo:
            for t in tok_sets[idx]:
                conteo_tok[t] = conteo_tok.get(t, 0) + 1
        comunes = {t for t, c in conteo_tok.items() if c / n >= umbral}

        if comunes:
            # Reconstruir en el orden en que aparecen en la primera descripción
            primera_norm = normalizar(descripciones[grupo[0]])
            nombre = " ".join(t for t in primera_norm.split() if t in comunes)
        else:
            # Fallback: descripción normalizada más corta del grupo
            nombre = min((normalizar(descripciones[i]) for i in grupo), key=len)

        resultado.append({"nombre": nombre.strip(), "variantes": n})

    # Ordenar por variantes desc (grupos más grandes primero → más relevantes)
    resultado.sort(key=lambda x: -x["variantes"])
    return resultado


@app.get("/api/buscar-productos", dependencies=[Depends(limites.limite_sugerencias)])
def buscar_productos(q: str = "", limite: int = 8):
    """
    Sugerencias para el alta y la edición de la canasta.

    22/12: primero el SEPA (como antes); si no trae nada —en Render el SEPA no baja, así
    que las sugerencias salían siempre vacías— se buscan en los precios online, que es de
    donde salen hoy las comparaciones. Con FUENTE_PRECIOS=sepa queda solo el SEPA.
    """
    q = (q or "").strip()
    limite = max(1, min(int(limite or 8), 15))
    sepa = _sugerencias_sepa(q, limite)
    if sepa or FUENTE_PRECIOS == "sepa":
        return {"sugerencias": sepa, "fuente": "sepa", "completo": True}
    sugerencias, completo = _sugerencias_online(q, limite)
    return {"sugerencias": sugerencias, "fuente": "online", "completo": completo}


# 22/12: sugerencias desde las tiendas online. Una búsqueda liviana (una página chica por
# cadena, timeouts cortos, sin reintentos) y un caché en memoria por texto, porque el
# frontend pregunta mientras el usuario escribe.
#
# 22/12 (segunda vuelta): cada súper se consulta por separado y en paralelo, y la respuesta
# sale con lo que llegó en SUGERENCIAS_ESPERA_S. Antes se esperaba al más lento (y Coto iba
# después de VTEX), así que la lista tardaba varios segundos. Los súper que no llegaron a
# tiempo terminan en segundo plano y completan el caché: la respuesta dice `completo: false`
# y el frontend vuelve a preguntar una vez.
SUGERENCIAS_TTL_S = 30 * 60
SUGERENCIAS_CACHE_MAX = 300
SUGERENCIAS_ESPERA_S = float(os.environ.get("SUGERENCIAS_ESPERA_S", "1.8"))
_cache_sugerencias: dict[str, tuple[float, list]] = {}
_sugerencias_en_curso: dict[str, list] = {}
import threading as _threading
_lock_sugerencias = _threading.Lock()
_fuente_sugerencias = None
_pool_sugerencias = None


def _get_fuente_sugerencias():
    global _fuente_sugerencias
    if _fuente_sugerencias is None:
        _fuente_sugerencias = FuenteCompuesta(
            FuenteVTEX(timeout=(3, 5), max_reintentos=1, pagina=12),
            FuenteCoto(timeout=(3, 5)),
        )
    return _fuente_sugerencias


def _get_pool_sugerencias():
    global _pool_sugerencias
    if _pool_sugerencias is None:
        from concurrent.futures import ThreadPoolExecutor
        _pool_sugerencias = ThreadPoolExecutor(max_workers=16, thread_name_prefix="sugerencias")
    return _pool_sugerencias


def _tareas_sugerencias(fuente) -> list[tuple]:
    """(fuente, cadenas) por súper: una FuenteCompuesta se abre en una tarea por cadena."""
    subfuentes = getattr(fuente, "fuentes", None)
    if not subfuentes:
        return [(fuente, None)]
    tareas = []
    for f in subfuentes:
        try:
            cadenas = list(f.cadenas_soportadas())
        except Exception:                             # noqa: BLE001
            cadenas = []
        tareas += [(f, [c]) for c in cadenas] or [(f, None)]
    return tareas


def _buscar_una(fuente, q: str, cadenas):
    try:
        return fuente.buscar(q, cadenas)
    except Exception as e:                            # noqa: BLE001 — sugerir nunca rompe el alta
        log.warning(f"sugerencias online error ({getattr(fuente, 'nombre', '?')}): {e}")
        return Resultado(consultadas=list(cadenas or []),
                         fallidas={c: str(e)[:120] for c in (cadenas or ["?"])})


def _agrupar_sugerencias(ofertas, toks: list[str]) -> list[dict]:
    grupos: dict[str, dict] = {}
    for o in ofertas:
        if not o.producto or not o.precio or o.precio <= 0 or not o.disponible:
            continue
        clave = normalizar(o.producto)
        g = grupos.get(clave)
        if g is None:
            g = grupos[clave] = {"nombre": o.producto.strip(), "marca": o.marca or None,
                                 "ean": o.ean or None, "precio_desde": float(o.precio),
                                 "cadena_mas_barata": o.cadena, "precios": {},
                                 "unidad_medida": o.unidad_medida or None,
                                 "imagen": getattr(o, "imagen", None)}
        previo = g["precios"].get(o.cadena)
        if previo is None or float(o.precio) < previo:
            g["precios"][o.cadena] = float(o.precio)
        if float(o.precio) < g["precio_desde"]:
            g.update(precio_desde=float(o.precio), cadena_mas_barata=o.cadena,
                     unidad_medida=o.unidad_medida or None)
        for campo, valor in (("marca", o.marca), ("ean", o.ean), ("imagen", getattr(o, "imagen", None))):
            if not g[campo] and valor:
                g[campo] = valor

    def _todas_las_palabras(clave: str) -> bool:
        return all(t in clave for t in toks)

    orden = sorted(grupos.items(), key=lambda kv: (
        not _todas_las_palabras(kv[0]), -len(kv[1]["precios"]), kv[1]["precio_desde"]))
    sugerencias = []
    for _, g in orden[:15]:
        precios = dict(sorted(g.pop("precios").items(), key=lambda kv: kv[1]))
        sugerencias.append({**g, "precio_desde": round(g["precio_desde"], 2),
                            "precios": {c: round(p, 2) for c, p in precios.items()},
                            "cadenas": sorted(precios), "variantes": len(precios)})
    return sugerencias


def _guardar_sugerencias(q_norm: str, sugerencias: list, resultados: list) -> None:
    # Un vacío por red caída no se guarda: el próximo intento puede andar.
    if not sugerencias and any(r.fallidas for r in resultados):
        return
    if len(_cache_sugerencias) >= SUGERENCIAS_CACHE_MAX and q_norm not in _cache_sugerencias:
        _cache_sugerencias.pop(next(iter(_cache_sugerencias)))
    _cache_sugerencias[q_norm] = (time.monotonic(), sugerencias)


def _sugerencias_online(q: str, limite: int = 8) -> tuple[list[dict], bool]:
    """
    Productos que las tiendas online devuelven para `q`, agrupados por nombre.

    Devuelve (sugerencias, completo). Cada sugerencia: {nombre, variantes (cuántos súper lo
    tienen), marca, ean, imagen, precio_desde, cadena_mas_barata, precios (súper -> precio,
    del más barato al más caro), cadenas, unidad_medida}. Primero los que tienen todas las
    palabras escritas en el nombre; después los que están en más súper; a igualdad, el más
    barato. `completo` es False si algún súper no contestó a tiempo y sigue buscando en
    segundo plano. Nunca levanta: sin datos devuelve ([], True).
    """
    from concurrent.futures import wait as _esperar

    q_norm = normalizar(q)
    toks = [t for t in q_norm.split() if len(t) > 1 and t not in _STOPWORDS]
    if len(q_norm) < 3 or not toks:
        return [], True

    guardado = _cache_sugerencias.get(q_norm)
    if guardado and time.monotonic() - guardado[0] < SUGERENCIAS_TTL_S:
        return guardado[1][:limite], True

    with _lock_sugerencias:
        futuros = _sugerencias_en_curso.get(q_norm)
        nuevo = futuros is None
        if nuevo:
            pool = _get_pool_sugerencias()
            futuros = [pool.submit(_buscar_una, f, q, cadenas)
                       for f, cadenas in _tareas_sugerencias(_get_fuente_sugerencias())]
            _sugerencias_en_curso[q_norm] = futuros
    if nuevo:
        for f in futuros:
            f.add_done_callback(lambda _f, fs=futuros: _cerrar_sugerencias(q_norm, fs, toks))

    listos, pendientes = _esperar(futuros, timeout=SUGERENCIAS_ESPERA_S)
    if not pendientes:
        _cerrar_sugerencias(q_norm, futuros, toks)
    resultados = [f.result() for f in listos]
    sugerencias = _agrupar_sugerencias([o for r in resultados for o in r.ofertas], toks)
    return sugerencias[:limite], not pendientes


def _cerrar_sugerencias(q_norm: str, futuros: list, toks: list[str]) -> None:
    """Cuando terminaron todos los súper de una búsqueda: guarda el resultado entero en el caché."""
    with _lock_sugerencias:
        if not all(f.done() for f in futuros) or _sugerencias_en_curso.get(q_norm) is not futuros:
            return
        _sugerencias_en_curso.pop(q_norm, None)
        resultados = [f.result() for f in futuros]
        _guardar_sugerencias(
            q_norm, _agrupar_sugerencias([o for r in resultados for o in r.ofertas], toks), resultados)


def _sugerencias_sepa(q: str, limite: int = 8) -> list[dict]:
    """
    Devuelve hasta `limite` nombres canónicos agrupados del SEPA que contengan `q`.
    Cada sugerencia tiene {"nombre": str, "variantes": int}.
    Lee el parquet row-group por row-group (max ~200k filas por parquet) — nunca
    carga el archivo completo en RAM.
    Devuelve lista vacía si el caché no está listo — graceful degradation.
    """
    q = q.strip()
    if len(q) < 2:
        return []

    dia_hoy = _ahora().weekday()
    if dia_hoy not in _cache:
        return []

    _, prod_path, _ = _cache[dia_hoy]
    if not prod_path:
        return []

    q_norm = normalizar(q)
    toks = [t for t in q_norm.split() if len(t) > 1]
    if not toks:
        return []

    import json as _json
    try:
        paths_por_cadena = _json.loads(prod_path)
    except Exception:
        return []

    parquet_paths = [p for p in paths_por_cadena.values() if os.path.exists(p)]
    if not parquet_paths:
        return []

    try:
        # Fase 1: scan liviano — acumular descripciones únicas con frecuencia
        conteo: dict[str, int] = {}
        MAX_FILAS_SCAN = 200_000   # por parquet — nunca cargamos el archivo entero
        POOL_MAXIMO = limite * 30  # pool pre-agrupación; ~240 para limite=8

        for parquet_path in paths_por_cadena.values():
            if not os.path.exists(parquet_path):
                continue
            filas_vistas = 0
            try:
                pf = pq.ParquetFile(parquet_path)
                for rg_batch in pf.iter_batches(
                    batch_size=10_000,
                    columns=["_desc_norm", "productos_descripcion"],
                ):
                    if filas_vistas >= MAX_FILAS_SCAN:
                        break

                    chunk = rg_batch.to_pandas()
                    filas_vistas += len(chunk)

                    mask = pd.Series(True, index=chunk.index)
                    for tok in toks:
                        mask &= chunk["_desc_norm"].str.contains(re.escape(tok), na=False)

                    for desc in chunk.loc[mask, "productos_descripcion"]:
                        conteo[desc] = conteo.get(desc, 0) + 1

                    del chunk
                    if len(conteo) >= POOL_MAXIMO:
                        break
            except Exception as e:
                log.warning(f"buscar_productos parquet error ({parquet_path}): {e}")
                continue

        if not conteo:
            return []

        # Fase 2: agrupar el pool y devolver nombres canónicos
        pool = sorted(conteo, key=lambda k: -conteo[k])[:POOL_MAXIMO]
        canonicos = _agrupar_en_canonicos(pool)[:limite]

        return canonicos

    except Exception as e:
        log.warning(f"buscar_productos error: {e}")
        return []


# ─────────────────────────────────────────────
#  RESOLUCIÓN DE FUENTE (roadmap 4.2)
# ─────────────────────────────────────────────

_fuente_online = None


@app.get("/api/producto-por-ean", dependencies=[Depends(limites.limite_ean)])
def producto_por_ean(ean: str = ""):
    """
    22/12 (escáner): nombre y marca del producto con ese código de barras, leídos de las
    tiendas VTEX. El frontend lo usa para completar el alta; el EAN viaja en el ítem y
    `buscar_precios_online` lo prefiere al comparar.
    """
    ean = ean.strip()
    if not ean.isdigit() or not 8 <= len(ean) <= 14:
        raise HTTPException(400, "El código tiene que tener entre 8 y 14 números.")
    res = FuenteVTEX().buscar_ean(ean)
    ofertas = [o for o in res.ofertas if (o.ean or "").strip() == ean] or res.ofertas
    if not ofertas:
        raise HTTPException(404, "No encontré ese código en los supermercados online.")
    # El nombre que más se repite entre cadenas; a igualdad, el más corto.
    conteo: dict[str, int] = {}
    for o in ofertas:
        conteo[o.producto] = conteo.get(o.producto, 0) + 1
    nombre = min(conteo, key=lambda n: (-conteo[n], len(n)))
    marca = next((o.marca for o in ofertas if o.producto == nombre and o.marca), None)
    # 22/12: el precio online de cada súper, para la pantalla "Escanear un producto" del
    # inicio. Uno por cadena (el más barato si trae más de uno), del más barato al más caro.
    por_cadena = {}
    for o in ofertas:
        if not o.disponible or not o.precio:
            continue
        if o.cadena not in por_cadena or o.precio < por_cadena[o.cadena].precio:
            por_cadena[o.cadena] = o
    precios = [{
        "cadena": o.cadena,
        "precio": round(o.precio, 2),
        "precio_lista": round(o.precio_lista, 2) if o.precio_lista and o.precio_lista > o.precio else None,
        "unidad_medida": o.unidad_medida,
    } for o in sorted(por_cadena.values(), key=lambda o: o.precio)]
    return {"ean": ean, "nombre": nombre, "marca": marca,
            "cadenas": sorted({o.cadena for o in ofertas}), "precios": precios}


def _get_fuente_online():
    """Instancia perezosa: si nunca se usa el modo online, no se crea nada."""
    global _fuente_online
    if _fuente_online is None:
        # 22/12 (topes): 10 minutos de caché por búsqueda (limites.FuenteConCache).
        _fuente_online = limites.FuenteConCache(FuenteCompuesta(FuenteVTEX(), FuenteCoto()))
    return _fuente_online


def _cadenas_a_consultar(lat, lon, radio_km) -> tuple[list, dict]:
    """
    Qué cadenas preguntar, según el catálogo estático de sucursales.

    Devuelve (cadenas, info). El catálogo no depende de la red: es la mitad del
    diseño que permite que la app degrade en vez de morir cuando cae la fuente
    de precios.
    """
    soportadas = set(_get_fuente_online().cadenas_soportadas())
    resumen_cat = sucursales.resumen()
    con_geo = set(resumen_cat["por_cadena"])
    sin_geo = sorted(soportadas - con_geo)
    # Si el catálogo no cargó, "no hay cadenas cerca" es una conclusión falsa:
    # no sabemos qué hay cerca. Se arrastra para no culpar al radio de búsqueda.
    problema_cat = resumen_cat.get("problema")

    if lat is None or lon is None:
        # Sin coordenadas no hay filtro posible; se consultan todas.
        info = {"filtro_geografico": False, "motivo": "sin lat/lon",
                "cadenas_sin_geo": sin_geo, "catalogo_problema": problema_cat}
        return sorted(soportadas), info

    cerca = sucursales.cadenas_cerca(lat, lon, radio_km)
    elegidas = [c for c in cerca if c in soportadas]
    if INCLUIR_CADENAS_SIN_GEO:
        elegidas += sin_geo

    return sorted(set(elegidas)), {
        "filtro_geografico": True,
        "radio_km": radio_km,
        "distancias_km": cerca,
        "cadenas_sin_geo": sin_geo,
        "cadenas_sin_geo_incluidas": INCLUIR_CADENAS_SIN_GEO,
        "catalogo_problema": problema_cat,
    }


def _motivo_sepa(e: Exception) -> str:
    """
    Por qué no se usó el SEPA, en una frase y sin la URL interna.

    `str(e)` de requests trae el dataset completo ("403 Client Error: Forbidden
    for url: https://datos.produccion.gob.ar/dataset/6f47.../resource/d076...")
    y eso llegaba tal cual al cliente: no le dice nada al usuario y expone el
    detalle de una fuente que ya no es la principal. El texto completo sigue
    yendo al log, que es donde sirve.
    """
    if isinstance(e, SepaSinCache):
        return "sin datos del SEPA en caché"
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status:
        return f"el portal del SEPA respondió HTTP {status}"
    return type(e).__name__


async def _resolver_precios(req, dia: int, canasta: list) -> tuple[dict, dict]:
    """
    Obtiene precios de la fuente que corresponda. Devuelve (precios, meta).

    `precios` tiene siempre la forma que consume el optimizador, venga de donde
    venga: {(cadena, producto): {"precio_min": float, "precio_por_100u": ...}}.
    Por eso `_analizar` y `_canasta_optima` no se tocaron.
    """
    import asyncio

    modo = FUENTE_PRECIOS if FUENTE_PRECIOS in ("sepa", "online", "auto") else "auto"
    meta = {"fuente_modo": modo, "origen_precios": None}

    # ── SEPA ──
    # En `auto` el SEPA se usa solo si YA está cargado: este camino no baja
    # nada. En `sepa` el comportamiento es el de siempre, incluida la descarga
    # — es el modo de reactivación manual.
    if modo in ("sepa", "auto"):
        try:
            df_suc, prod_path = await _obtener_datos(
                dia, permitir_descarga=(modo == "sepa"))
            precios = _buscar_precios(
                df_suc, prod_path, canasta,
                lat=req.lat, lon=req.lon, radio_km=req.radio_km,
                provincia=req.provincia,
            )
            if precios:
                meta.update(origen_precios="sepa",
                            fecha_datos=_cache.get(dia, (None, None, None))[2],
                            datos_degradados=dia in _degradado,
                            aviso=_aviso_datos(dia))
                return precios, meta
            if modo == "sepa":
                return {}, meta
            log.warning("[fuente] SEPA sin precios para la canasta — probando online")
            meta["sepa_sin_precios"] = True
        except Exception as e:
            if modo == "sepa":
                raise
            log.warning("[fuente] SEPA no disponible (%s: %s) — cayendo a online",
                        type(e).__name__, e)
            meta["sepa_error"] = _motivo_sepa(e)

    # ── Online ──
    cadenas, info_geo = _cadenas_a_consultar(req.lat, req.lon, req.radio_km)
    meta["geo"] = info_geo
    if not cadenas:
        meta["origen_precios"] = "online"
        # El catálogo roto y "no hay nada cerca" daban el mismo mensaje, y el
        # primero no se arregla agrandando el radio.
        meta["aviso"] = info_geo.get("catalogo_problema") or (
            "No hay sucursales de cadenas conocidas en el radio elegido. "
            "Probá aumentarlo.")
        return {}, meta

    loop = asyncio.get_event_loop()
    precios, meta_online = await loop.run_in_executor(
        None,
        lambda: buscar_precios_online(
            canasta, cadenas, _get_fuente_online(),
            normalizar, _extraer_cantidades_desc,
        ),
    )
    meta.update(meta_online)
    meta["origen_precios"] = "online"
    return precios, meta


@app.post("/api/comparar", dependencies=[Depends(limites.limite_comparar)])
async def comparar(req: ComparacionRequest):
    t0 = time.perf_counter()

    # 22/12 (topes): lista de hasta 50 productos y radio entre 0,5 y 20 km
    # (el máximo de la barra de la app). Ver limites.py.
    limites.validar_canasta(req.canasta)
    req.radio_km = limites.acotar_radio(req.radio_km)

    dia = req.dia if req.dia is not None else _ahora().weekday()

    if req.lat is None and req.lon is None and req.provincia is None:
        raise HTTPException(400, "Requerido: lat+lon o provincia")

    canasta = [p.model_dump() for p in req.canasta] if req.canasta else CANASTA_DEFAULT

    # Resolver promos:
    # 1. Si el cliente envía bancos_seleccionados → filtrar PROMOS_DEFAULT por banco+medio
    # 2. Si el cliente envía promos directamente → usarlas tal cual (modo avanzado / legacy)
    # 3. Si ninguna de las dos → sin promos (usuario omitió el paso)
    # Bancos que el usuario puede usar: filtran también las promos del sitio (22/12).
    bancos_usuario: set[str] = set()
    if req.bancos_seleccionados:
        bancos_usuario = {b.banco_id for b in req.bancos_seleccionados}
        # Un teaser del sitio "con MODO" le sirve a quien tenga un banco adherido y use MODO.
        if any(b.banco_id in BANCOS_MODO and b.usa_modo for b in req.bancos_seleccionados):
            bancos_usuario.add("MODO")
        # 22/12: banco + medio + marca, y las de MODO para cualquier banco adherido.
        # Acá solo se sacan las vencidas: las que empiezan más adelante (sáb 26/12) las
        # ve el mejor día de la semana, que filtra por la fecha de cada día.
        no_vencidas = [p for p in PROMOS_DEFAULT
                       if not p.get("vigente_hasta") or p["vigente_hasta"] >= _hoy()]
        promos = medios_pago.filtrar_promos(no_vencidas, req.bancos_seleccionados)
    elif req.promos:
        promos = [p.model_dump() for p in req.promos]
        bancos_usuario = {p["banco"] for p in promos if p.get("banco")}
    else:
        promos = []

    try:
        precios, meta_fuente = await _resolver_precios(req, dia, canasta)
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error obteniendo precios: {e}")
        raise HTTPException(503, f"Error obteniendo precios: {str(e)}")

    if not precios:
        problema_cat = (meta_fuente.get("geo") or {}).get("catalogo_problema")
        detalle = meta_fuente.get("aviso") or (
            f"No se encontraron precios dentro de {req.radio_km:.0f} km de tu ubicación."
        )
        # Sugerir "agrandá el radio" cuando el catálogo de sucursales no cargó
        # manda al usuario a repetir algo que no puede funcionar.
        sugerencia = "" if problema_cat else " Probá aumentar el radio de búsqueda."
        raise HTTPException(404, f"{detalle}{sugerencia} "
                                 f"(fuente: {meta_fuente.get('origen_precios') or 'ninguna'})")

    # roadmap 4.1: promos del sitio, que le ganan a PROMOS_DEFAULT.
    # Con precios del SEPA esto queda vacío y el comportamiento es el de antes.
    promos_del_sitio, meta_promos = promos_sitio.extraer(precios)
    # Los teasers que no se pudieron interpretar viajan en la respuesta: si el
    # sitio cambia el formato, la app cae a PROMOS_DEFAULT —que puede estar
    # vencida— y este contador es lo único que lo hace visible.
    if meta_promos["teasers_vistos"]:
        meta_fuente["promos_sitio_meta"] = meta_promos

    # Los dos consumidores de abajo recorren CADENAS_KEYWORDS —la constante de la
    # ruta SEPA— para leer precios que hoy llegan de la ruta online. Una cadena
    # que no esté en esa tabla se consulta, se matchea, cuenta en `n_precios` y
    # después desaparece del ranking sin una línea de log. Hoy los dos conjuntos
    # coinciden; esto avisa el día que dejen de coincidir.
    cadenas_ignoradas = sorted({c for c, _ in precios} - set(CADENAS_KEYWORDS))
    if cadenas_ignoradas:
        log.error("[comparar] %d precio(s) descartados: %s no está(n) en "
                  "CADENAS_KEYWORDS — el ranking y el óptimo los ignoran",
                  sum(1 for c, _ in precios if c in set(cadenas_ignoradas)),
                  ", ".join(cadenas_ignoradas))
        meta_fuente["cadenas_ignoradas"] = cadenas_ignoradas

    # Solo las del sitio que el usuario puede usar entran al cálculo. La respuesta
    # (`promos_sitio`) sigue mostrando todas: es información de la cadena.
    promos_sitio_usables = promos_sitio.filtrar_para_usuario(promos_del_sitio, bancos_usuario)

    resultado    = _analizar(canasta, precios, _promos_vigentes(promos), dia, promos_sitio_usables,
                             dia_hoy=_ahora().weekday())
    optimo       = _canasta_optima(canasta, precios)
    optimo["comparacion"] = _comparar_con_un_solo_super(optimo, resultado)
    mejor_dia    = _mejor_dia_semana(canasta, precios, promos, promos_sitio_usables, optimo)

    # 22/12 (4ta vuelta): "voy cualquier día" → se compara el día que más conviene.
    # Los precios son los mismos (los de hoy); cambian las promos de ese día.
    dia_elegido = None
    dia_precios = dia   # el día con que se pidieron los precios (caché del SEPA)
    if req.cualquier_dia:
        dia_elegido = _elegir_dia(mejor_dia)
        if dia_elegido and dia_elegido["en_dias"] > 0:
            dia_precios, dia = dia, dia_elegido["dia"]
            resultado = _analizar(canasta, precios, _promos_vigentes(promos, dia_elegido["fecha_iso"]),
                                  dia, promos_sitio_usables, dia_hoy=_ahora().weekday())
            optimo["comparacion"] = _comparar_con_un_solo_super(optimo, resultado)

    # ── Fichas por supermercado (Bloque A paso 3) ──
    # Qué cadenas merecen ficha: las que se consultaron, no solo las que dieron
    # precio. Una cadena que está en tu radio y no tiene NADA de la canasta es
    # información; hoy desaparecía y se veía igual que "no está cerca tuyo".
    cadenas_ficha = sorted(set(
        meta_fuente.get("cadenas_consultadas") or [c for c, _ in precios]
    ))
    promedios = _promedios_por_producto(canasta, precios)
    fichas = _fichas(canasta, precios, resultado, promedios, cadenas_ficha,
                     promos_sitio_usables)
    sin_ninguna = _sin_ninguna_cadena(canasta, precios)
    sin_ninguna_motivo = _motivo_sin_ninguna(canasta, precios)

    # Ordenar cadenas por total_final
    ranking = sorted(
        [(cadena, d) for cadena, d in resultado.items() if d["total_base"] > 0],
        key=lambda x: x[1]["total_final"]
    )

    elapsed = time.perf_counter() - t0
    log.info(f"/comparar completado en {elapsed:.1f}s")

    fecha_datos = _cache.get(dia_precios, (None, None, None))[2]   # "YYYY-MM-DD" o None
    online = meta_fuente.get("origen_precios") == "online"

    return {
        "dia": dia,
        # roadmap 4.2: de dónde salieron estos precios
        "origen_precios": meta_fuente.get("origen_precios"),
        "fuente": meta_fuente,
        # roadmap 4.1: promos leídas del sitio, por cadena
        "promos_sitio": promos_sitio.a_json(promos_del_sitio),
        "elapsed_s": round(elapsed, 2),
        # Bloque A paso 3: las fichas reemplazan al ranking. Ordenadas por
        # cobertura y después alfabético — el orden no afirma nada.
        "fichas": fichas,
        "sin_ninguna_cadena": sin_ninguna,   # no penalizan a ninguna ficha
        "sin_ninguna_motivo": sin_ninguna_motivo,   # Tarea 26 (d): por qué, producto por producto
        "n_pedidos": len(canasta),           # para el aviso "4 de los 6 que pediste"
        # DEPRECADO: `ranking` sobrevive una release porque App.jsx:205 lo lee sin
        # optional chaining y sacarlo ahora rompe producción entre el deploy del
        # backend y el del frontend. Se borra junto con `_analizar` en la limpieza
        # posterior a la Tarea 14.
        "ranking": [
            {
                "cadena": c,
                **d,
                "total_sin_promo": d["total_base"],          # alias explícito para el frontend
                "cobertura_pct": round(d["n_encontrados"] / d["n_total"] * 100, 1) if d["n_total"] else 0,
            }
            for c, d in ranking
        ],
        "optimo": optimo,
        # 22/12: el mejor día de los próximos 7 con las promos del usuario (None sin promos)
        "mejor_dia": mejor_dia,
        # 22/12 (4ta vuelta): con `cualquier_dia`, el día que se eligió (None = hoy, da igual)
        "cualquier_dia": req.cualquier_dia,
        "dia_elegido": dia_elegido,
        # 22/12 (3ra vuelta): si las promos de los bancos vencieron, la app lo dice
        "promos_estado": _estado_promos(),
        "n_precios": len(precios),
        "fecha_datos": fecha_datos,   # cuándo se descargó el ZIP del SEPA
        # roadmap 0.2: True si estos precios NO son de hoy porque el SEPA falló
        "datos_degradados": (dia_precios in _degradado) and not online,
        # Con precios online el aviso viene del resultado de la fuente, no del caché SEPA.
        "aviso_datos": meta_fuente.get("aviso") if online else _aviso_datos(dia_precios),
    }


@app.post("/api/precargar/{dia}", dependencies=SOLO_ADMIN)
async def precargar(dia: int, background_tasks: BackgroundTasks):
    """Endpoint para precargar un día específico."""

    if dia not in range(7):
        raise HTTPException(400, "dia debe ser 0-6 (lunes=0, domingo=6)")

    # Si ya está descargando, no lanzar segunda descarga
    if dia in _descarga_en_progreso:
        return {"ok": True, "dia": dia, "status": "en_progreso",
                "message": f"Descarga ya en curso para día {dia}"}

    # Si ya está en cache válido, no hacer nada
    fecha_hoy = _ahora().strftime("%Y-%m-%d")
    if dia in _cache:
        _, prod_path, fecha_cache = _cache[dia]
        if fecha_cache == fecha_hoy and _prod_path_valido(prod_path):
            return {"ok": True, "dia": dia, "status": "listo",
                    "message": f"Día {dia} ya en cache"}

    background_tasks.add_task(_bg_descargar, dia)

    return {
        "ok": True,
        "dia": dia,
        "status": "iniciado",
        "message": f"Precarga iniciada para dia {dia}. Monitoreá con GET /api/status"
    }



@app.get("/api/diagnostico-sucursales")
def diagnostico_sucursales(lat: float, lon: float, radio_km: float = 20.0):
    """
    Diagnóstico: qué sucursales del dataset existen cerca de las coordenadas dadas.
    Útil para verificar si el filtro geográfico funciona correctamente.
    Devuelve las sucursales más cercanas con su distancia real.
    """
    dia_hoy = _ahora().weekday()
    if dia_hoy not in _cache:
        raise HTTPException(503, "Cache no disponible — esperá que termine la precarga")

    df_suc, _, _ = _cache[dia_hoy]

    lat_arr = pd.to_numeric(df_suc["sucursales_latitud"],  errors="coerce").values.astype("float64")
    lon_arr = pd.to_numeric(df_suc["sucursales_longitud"], errors="coerce").values.astype("float64")
    valid   = ~(np.isnan(lat_arr) | np.isnan(lon_arr))

    lv, lnv = lat_arr[valid], lon_arr[valid]
    dlat = np.radians(lv - lat); dlon = np.radians(lnv - lon)
    a    = np.sin(dlat/2)**2 + np.cos(np.radians(lat)) * np.cos(np.radians(lv)) * np.sin(dlon/2)**2
    dist_all = 6371.0 * 2 * np.arcsin(np.sqrt(np.clip(a, 0, 1)))

    df_valid = df_suc[valid].copy()
    df_valid["_dist_km"] = dist_all
    df_radio  = df_valid[df_valid["_dist_km"] <= radio_km].sort_values("_dist_km")

    n_total   = len(df_suc)
    n_con_coord = int(valid.sum())
    n_en_radio  = len(df_radio)

    # Top 20 más cercanas
    cols_out = ["comercio_razon_social", "comercio_bandera_nombre",
                "sucursales_provincia", "sucursales_latitud", "sucursales_longitud", "_dist_km"]
    cols_out = [c for c in cols_out if c in df_radio.columns]
    top20 = df_radio[cols_out].head(20).to_dict(orient="records")

    for row in top20:
        row["_cadena_detectada"] = asignar_cadena(str(row.get("comercio_razon_social", "")), str(row.get("comercio_bandera_nombre", "")))
        row["_dist_km"] = round(row["_dist_km"], 2)

    return {
        "lat": lat, "lon": lon, "radio_km": radio_km,
        "total_sucursales_dataset": n_total,
        "con_coordenadas": n_con_coord,
        "en_radio": n_en_radio,
        "top20_mas_cercanas": top20,
    }


@app.get("/api/diagnostico-cencosud")
def diagnostico_cencosud():
    """
    Muestra TODAS las sucursales de Cencosud (Vea/Jumbo/Disco) en el dataset,
    incluyendo las que no tienen coordenadas.
    """
    try:
        dia_hoy = _ahora().weekday()
        if dia_hoy not in _cache:
            raise HTTPException(503, "Cache no disponible — esperá que termine la precarga")

        cached = _cache[dia_hoy]
        df_suc = cached[0].copy()

        log.info(f"[diag-cencosud] columnas: {list(df_suc.columns)}")
        log.info(f"[diag-cencosud] total filas: {len(df_suc)}")

        col_rs  = next((c for c in df_suc.columns if "razon_social"   in c.lower()), None)
        col_ban = next((c for c in df_suc.columns if "bandera_nombre" in c.lower()), None)

        log.info(f"[diag-cencosud] col_rs={col_rs}, col_ban={col_ban}")

        if col_rs is None and col_ban is None:
            return {"error": "No se encontraron columnas razon_social ni bandera_nombre", "columnas": list(df_suc.columns)}

        mask = pd.Series([False] * len(df_suc), index=df_suc.index)
        if col_rs:
            mask = mask | df_suc[col_rs].astype(str).str.contains("Cencosud", case=False, na=False)
        if col_ban:
            mask = mask | df_suc[col_ban].astype(str).str.contains("Vea|Jumbo|Disco", case=False, na=False)

        cencosud = df_suc[mask].copy()
        log.info(f"[diag-cencosud] filas Cencosud: {len(cencosud)}")

        if cencosud.empty:
            return {
                "total_cencosud": 0,
                "con_coordenadas": 0,
                "sin_coordenadas": 0,
                "columnas_disponibles": list(df_suc.columns),
                "sucursales": [],
            }

        col_lat = next((c for c in cencosud.columns if "latitud"  in c.lower()), None)
        col_lon = next((c for c in cencosud.columns if "longitud" in c.lower()), None)
        if col_lat and col_lon:
            tiene_lat = pd.to_numeric(cencosud[col_lat], errors="coerce").notna()
            tiene_lon = pd.to_numeric(cencosud[col_lon], errors="coerce").notna()
            con_coords = int((tiene_lat & tiene_lon).sum())
        else:
            con_coords = 0

        cols_deseadas = [
            "sucursales_id", "sucursales_nombre", "sucursales_direccion",
            "sucursales_localidad", "sucursales_provincia",
            "sucursales_latitud", "sucursales_longitud",
            "comercio_bandera_nombre", "comercio_razon_social",
        ]
        cols = [c for c in cols_deseadas if c in cencosud.columns]

        records = []
        for row in cencosud[cols].itertuples(index=False):
            r = {}
            for c, v in zip(cols, row):
                r[c] = None if (isinstance(v, float) and math.isnan(v)) else v
            records.append(r)

        return {
            "total_cencosud": len(cencosud),
            "con_coordenadas": con_coords,
            "sin_coordenadas": len(cencosud) - con_coords,
            "sucursales": records,
        }

    except HTTPException:
        raise
    except Exception as e:
        log.exception("[diag-cencosud] ERROR")
        raise HTTPException(500, f"Error interno: {str(e)}")


@app.get("/api/diagnostico-zip", dependencies=SOLO_ADMIN)
def diagnostico_zip(dia: int = 1, n_inner: int = 3):
    """
    Endpoint de diagnóstico temporal. Descarga el ZIP SEPA de `dia`,
    inspecciona los primeros `n_inner` ZIPs internos y devuelve:
    - nombres de archivos dentro de cada inner ZIP
    - columnas de cada CSV (leyendo solo la cabecera, 2KB)
    - tipo detectado por _clasificar_csv
    - cadena detectada por asignar_cadena
    NO procesa productos, NO escribe nada a disco.
    Útil para entender por qué el filtro de cadena no está funcionando.
    """
    import shutil

    url = SEPA_URLS.get(dia)
    if not url:
        raise HTTPException(400, f"dia {dia} no válido")

    n_inner = max(1, min(n_inner, 5))  # techo de seguridad

    resultado = []
    zip_path = os.path.join(CACHE_DIR, f"_diag_dia{dia}.zip")

    try:
        log.info(f"[diag] Descargando ZIP dia {dia}...")
        resp = requests.get(url, stream=True, timeout=(15, 600))
        resp.raise_for_status()
        with open(zip_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=4 * 1024 * 1024):
                if chunk:
                    f.write(chunk)
        log.info(f"[diag] Descarga completa")

        inner_tmp = os.path.join(CACHE_DIR, "_diag_inner.zip")

        with open(zip_path, "rb") as fz:
            with zipfile.ZipFile(fz) as z_outer:
                inner_zips = [n for n in z_outer.namelist()
                              if n.lower().endswith(".zip") and not n.endswith("/")]
                log.info(f"[diag] {len(inner_zips)} ZIPs internos — inspeccionando primeros {n_inner}")

                for inner_name in inner_zips[:n_inner]:
                    info_inner = {"inner_zip": inner_name, "csvs": [], "cadena_detectada": None, "razon": "", "bandera": ""}
                    try:
                        with z_outer.open(inner_name) as src, open(inner_tmp, "wb") as dst:
                            shutil.copyfileobj(src, dst, length=4 * 1024 * 1024)

                        with zipfile.ZipFile(inner_tmp) as z_inner:
                            for csv_name in z_inner.namelist():
                                if not csv_name.lower().endswith(".csv"):
                                    continue
                                with z_inner.open(csv_name) as _fh:
                                    raw_head = _fh.read(2048)
                                sep_h = _detectar_sep(raw_head)
                                try:
                                    head_df = pd.read_csv(
                                        io.BytesIO(raw_head), sep=sep_h, dtype=str,
                                        nrows=2, on_bad_lines="skip")
                                    head_df.columns = [c.strip().lower().replace(" ", "_")
                                                       for c in head_df.columns]
                                    tipo = _clasificar_csv(head_df, csv_name)
                                    cols = list(head_df.columns)
                                    # muestra de valores de la primera fila para contexto
                                    fila0 = head_df.iloc[0].to_dict() if len(head_df) > 0 else {}
                                    # extraer razon/bandera si es CSV de comercio
                                    if tipo == "comercio":
                                        info_inner["razon"]   = str(fila0.get("comercio_razon_social", ""))
                                        info_inner["bandera"] = str(fila0.get("comercio_bandera_nombre", ""))
                                except Exception as e:
                                    tipo = f"error: {e}"
                                    cols = []
                                    fila0 = {}

                                info_inner["csvs"].append({
                                    "csv": csv_name,
                                    "sep": sep_h,
                                    "tipo": tipo,
                                    "columnas": cols,
                                    "fila0_muestra": {k: str(v)[:60] for k, v in list(fila0.items())[:6]},
                                })

                        cadena = asignar_cadena(info_inner["razon"], info_inner["bandera"])
                        info_inner["cadena_detectada"] = cadena

                    except Exception as e:
                        info_inner["error"] = str(e)
                    finally:
                        try: os.remove(inner_tmp)
                        except FileNotFoundError: pass

                    resultado.append(info_inner)

    finally:
        try: os.remove(zip_path)
        except FileNotFoundError: pass

    return {
        "dia": dia,
        "total_inner_zips_en_outer": len(inner_zips) if resultado else "?",
        "inspeccionados": len(resultado),
        "resultado": resultado,
    }
# ─────────────────────────────────────────────
#  DIAGNÓSTICO DE RED (roadmap 0.1 / fuentes alternativas)
# ─────────────────────────────────────────────

# Objetivos fijos y hardcodeados a propósito: el endpoint NO acepta URLs del
# usuario. Si aceptara, sería un SSRF de manual (T.1 del roadmap: la API es
# pública y sin auth). Para agregar un objetivo se toca esta lista y se deploya.
#
# `sonda`:
#   "range" → GET con Range: bytes=0-1023. Baja 1 KB, no 300 MB. Sirve para el
#             ZIP del SEPA sin quemar RAM ni tiempo.
#   "get"   → GET normal, se leen los primeros bytes y se corta.
_DIAG_TARGETS = [
    {
        "id": "sepa_zip",
        "desc": "El ZIP del SEPA que usa el backend (día lunes)",
        "url": SEPA_URLS[0],
        "sonda": "range",
        "critico": True,
    },
    {
        "id": "sepa_portal",
        "desc": "Portal de datos abiertos de Producción (host del SEPA)",
        "url": "https://datos.produccion.gob.ar/dataset/sepa-precios",
        "sonda": "get",
        "critico": True,
    },
    {
        "id": "precios_claros",
        "desc": "Precios Claros — mismo programa oficial, otra infraestructura",
        "url": "https://www.preciosclaros.gob.ar/",
        "sonda": "get",
        "critico": False,
    },
    {
        # Verificado 09/09/2026: datos.gob.ar ya no lista ningún dataset de
        # "produccion" — el portal nacional dejó de federarlo. No es un mirror.
        "id": "precios_claros_api",
        "desc": "Precios Claros — endpoint de datos que consume su propia SPA",
        "url": "https://www.preciosclaros.gob.ar/api/sucursales?limit=1",
        "sonda": "get",
        "critico": False,
    },
    {
        "id": "vtex_carrefour",
        "desc": "API de catálogo VTEX (Carrefour) — fuente alternativa candidata",
        "url": "https://www.carrefour.com.ar/api/catalog_system/pub/products/search/?ft=leche&_from=0&_to=0",
        "sonda": "get",
        "critico": False,
    },
    {
        "id": "control_github",
        "desc": "CONTROL: si esto falla, el problema es la salida a internet de Render",
        "url": "https://api.github.com/zen",
        "sonda": "get",
        "critico": False,
    },
]

# El backend hoy sale con el User-Agent por defecto de requests
# ("python-requests/2.32.3"), que es un disparador clásico de WAF. Probamos las
# dos variantes para saber si el bloqueo es por UA o por IP: es la diferencia
# entre "se arregla con una línea" y "hay que cambiar de origen".
_DIAG_UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

_DIAG_CONNECT_TIMEOUT = 8
_DIAG_READ_TIMEOUT    = 12


def _diag_capa_red(host: str) -> dict:
    """
    Separa DNS de TCP. Es la distinción que importa: el CONTEXTO dice que desde
    Render los paquetes ni llegan (timeout de conexión) mientras que desde otros
    orígenes el borde contesta. Sin medir esto por separado no se puede saber si
    el bloqueo es de red o de aplicación.
    """
    import socket

    out = {"host": host}

    t0 = time.perf_counter()
    try:
        ips = sorted(set(socket.gethostbyname_ex(host)[2]))
        out["dns_ok"] = True
        out["dns_ms"] = round((time.perf_counter() - t0) * 1000)
        out["ips"] = ips
    except Exception as e:
        out["dns_ok"] = False
        out["dns_ms"] = round((time.perf_counter() - t0) * 1000)
        out["error"] = f"{type(e).__name__}: {e}"
        return out

    t0 = time.perf_counter()
    try:
        s = socket.create_connection((host, 443), timeout=_DIAG_CONNECT_TIMEOUT)
        s.close()
        out["tcp_ok"] = True
        out["tcp_ms"] = round((time.perf_counter() - t0) * 1000)
    except Exception as e:
        out["tcp_ok"] = False
        out["tcp_ms"] = round((time.perf_counter() - t0) * 1000)
        out["error"] = f"{type(e).__name__}: {e}"

    return out


def _diag_sonda_http(url: str, sonda: str, ua: Optional[str]) -> dict:
    """Un intento HTTP. Nunca baja más de ~1 KB del cuerpo."""
    headers = {}
    if ua:
        headers["User-Agent"] = ua
    if sonda == "range":
        headers["Range"] = "bytes=0-1023"

    t0 = time.perf_counter()
    try:
        resp = requests.get(
            url,
            headers=headers,
            stream=True,
            allow_redirects=True,
            timeout=(_DIAG_CONNECT_TIMEOUT, _DIAG_READ_TIMEOUT),
        )
        try:
            primeros = next(resp.iter_content(chunk_size=1024), b"") or b""
        finally:
            resp.close()

        return {
            "ok": resp.status_code < 400,
            "status": resp.status_code,
            "ms": round((time.perf_counter() - t0) * 1000),
            "content_type": resp.headers.get("content-type"),
            "content_length": resp.headers.get("content-length"),
            "server": resp.headers.get("server"),
            # Delatan al WAF cuando devuelve 403 sin decir por qué.
            "cf_ray": resp.headers.get("cf-ray"),
            "redirigido_a": resp.url if resp.url != url else None,
            "bytes_leidos": len(primeros),
        }
    except Exception as e:
        return {
            "ok": False,
            "status": None,
            "ms": round((time.perf_counter() - t0) * 1000),
            "error": f"{type(e).__name__}: {str(e)[:300]}",
        }


def _diag_un_target(t: dict) -> dict:
    from urllib.parse import urlparse

    host = urlparse(t["url"]).hostname or ""
    red = _diag_capa_red(host)

    res = {
        "id": t["id"],
        "desc": t["desc"],
        "url": t["url"],
        "critico": t["critico"],
        "red": red,
    }

    # Si ni siquiera hay TCP, las sondas HTTP solo agregan 20s de timeout.
    if not red.get("tcp_ok"):
        res["http_requests_ua"] = {"ok": False, "saltado": "sin TCP"}
        res["http_browser_ua"]  = {"ok": False, "saltado": "sin TCP"}
        res["veredicto"] = "BLOQUEO DE RED — los paquetes no llegan al host"
        return res

    # En paralelo: en serie el peor caso era 2x(connect+read) = 40s por objetivo,
    # demasiado para abrirlo desde el navegador.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_req = pool.submit(_diag_sonda_http, t["url"], t["sonda"], None)
        f_brw = pool.submit(_diag_sonda_http, t["url"], t["sonda"], _DIAG_UA_BROWSER)
        res["http_requests_ua"] = f_req.result()
        res["http_browser_ua"]  = f_brw.result()

    a = res["http_requests_ua"]
    b = res["http_browser_ua"]

    if a["ok"] and b["ok"]:
        res["veredicto"] = "OK"
    elif b["ok"] and not a["ok"]:
        res["veredicto"] = ("BLOQUEO POR USER-AGENT — anda con UA de navegador. "
                            "Se arregla mandando el header.")
    elif a["ok"] and not b["ok"]:
        res["veredicto"] = "RARO — anda con UA de requests pero no de navegador"
    elif a.get("status") or b.get("status"):
        st = b.get("status") or a.get("status")
        if st in (401, 403, 429):
            res["veredicto"] = (f"BLOQUEO DE APLICACIÓN (HTTP {st}) — el host contesta "
                                f"pero rechaza. WAF, geo o reputación de IP.")
        elif st in (404, 410):
            # No es un bloqueo: el host nos atiende bien, el recurso no está ahí.
            res["veredicto"] = (f"RECURSO INEXISTENTE (HTTP {st}) — el host responde "
                                f"normal. La URL cambió o el dataset se dio de baja.")
        elif st >= 500:
            res["veredicto"] = f"ERROR DEL SERVIDOR (HTTP {st}) — problema del origen, no nuestro."
        else:
            res["veredicto"] = f"HTTP {st} inesperado"
    else:
        err = (b.get("error") or a.get("error") or "")
        if "Timeout" in err:
            res["veredicto"] = "TIMEOUT HTTP — hay TCP pero la request no completa"
        elif "SSL" in err or "Certificate" in err:
            res["veredicto"] = f"FALLA TLS — TCP abre pero el handshake muere: {err[:120]}"
        else:
            res["veredicto"] = f"ERROR DE CONEXIÓN — {err[:160]}"

    return res


@app.get("/api/diagnostico-red")
def diagnostico_red():
    """
    Prueba, DESDE DONDE CORRE ESTE BACKEND, cada origen de datos candidato.

    Existe porque el 09/09/2026 descubrimos que el mismo host responde distinto
    según desde dónde se lo consulte: desde Render los paquetes no llegan, desde
    otros orígenes el borde contesta 403. Verificar desde un navegador no sirve
    para decidir nada.

    Por cada objetivo mide, en capas:
      1. DNS        → ¿resuelve? ¿a qué IPs?
      2. TCP :443   → ¿llegan los paquetes?   (acá muere hoy el SEPA en Render)
      3. HTTP x2    → con UA de requests y con UA de navegador

    No descarga datasets: usa Range para leer 1 KB. No escribe nada a disco.
    No acepta URLs del usuario: la lista de objetivos es fija (evita SSRF).
    """
    from concurrent.futures import ThreadPoolExecutor

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(_DIAG_TARGETS)) as pool:
        resultados = list(pool.map(_diag_un_target, _DIAG_TARGETS))

    criticos_ok = [r for r in resultados if r["critico"] and r["veredicto"] == "OK"]
    control     = next((r for r in resultados if r["id"] == "control_github"), None)

    if control and control["veredicto"] != "OK":
        resumen = ("La salida a internet de este host está rota o filtrada: falló "
                   "hasta el objetivo de control. El resto de los resultados no "
                   "es concluyente.")
    elif criticos_ok:
        resumen = "El SEPA es alcanzable desde acá. El problema no es de red."
    else:
        alt = [r["id"] for r in resultados
               if not r["critico"] and r["id"] != "control_github" and r["veredicto"] == "OK"]
        resumen = ("El SEPA NO es alcanzable desde acá. "
                   + (f"Sí responden: {', '.join(alt)}." if alt
                      else "Ninguna fuente alternativa respondió tampoco."))

    return {
        "ts": _ahora_iso(),
        "corriendo_en": os.environ.get("RENDER_SERVICE_NAME") or os.environ.get("HOSTNAME"),
        "region": os.environ.get("RENDER_REGION"),
        "ua_por_defecto": requests.utils.default_user_agent(),
        "duracion_ms": round((time.perf_counter() - t0) * 1000),
        "resumen": resumen,
        "objetivos": resultados,
    }


@app.get("/outliers")
def get_outliers(
    threshold: float = Query(default=3.0, gt=0),
    cadena: Optional[str] = Query(default=None),
    descripcion: Optional[str] = Query(default=None, description="Filtro parcial en _desc_norm"),
    limit: int = Query(default=100, le=1000),
):
    try:
        df = load_all_chains(PARQUET_DIR)
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    if cadena:
        df = df[df["_cadena"] == cadena]
    if descripcion:
        df = df[df["_desc_norm"].str.contains(descripcion, case=False, na=False)]

    outliers = detect_outliers(df=df, threshold=threshold)

    registros = (
        outliers.head(limit)
        .rename(columns={"_cadena": "cadena", "_precio": "precio",
                         "_desc_norm": "desc_norm",
                         "productos_descripcion": "descripcion"})
        .where(pd.notna(outliers.head(limit)), None)
        .to_dict(orient="records")
    )

    return {
        "resumen": outlier_summary(outliers),
        "threshold": threshold,
        "outliers": registros,
    }


@app.get("/outliers/cadenas")
def list_cadenas_outliers():
    try:
        df = load_all_chains(PARQUET_DIR)
        return {"cadenas": sorted(df["_cadena"].unique().tolist())}
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.get("/panel/outliers", response_class=HTMLResponse)
def panel_outliers():
    with open("static/outliers.html") as f:
        return f.read()