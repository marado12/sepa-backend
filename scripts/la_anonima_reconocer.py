#!/usr/bin/env python3
"""
Prueba de La Anónima desde una PC con internet de casa (22/12/2026).

Para qué sirve: desde servidores (Render, la nube) el sitio de La Anónima contesta
403, así que no sabemos cómo arma sus páginas ni qué dicen sus términos. Este script
pide unas pocas páginas, despacio, y las guarda tal cual para poder mirarlas. No
compra, no inicia sesión y no manda datos tuyos.

Uso (desde la carpeta del repo, solo Python, sin instalar nada):

    python scripts/la_anonima_reconocer.py

Deja todo en la carpeta `salida_la_anonima/` (no se sube al repo) y un resumen en
`salida_la_anonima/resumen.txt`.
"""
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SALIDA = Path(__file__).resolve().parent.parent / "salida_la_anonima"
UA = "Supercomparador-prueba/0.1 (uso personal, pocas paginas)"
PAUSA_S = 3
MAX_TERMINOS = 3

INICIOS = [
    "https://www.laanonima.com.ar/",
    "https://supermercado.laanonimaonline.com/",
]
ROBOTS = [u + "robots.txt" for u in INICIOS]
BUSQUEDAS = [
    "https://supermercado.laanonimaonline.com/buscar?pag=1&clave=leche",
]
PALABRAS_TERMINOS = ("termino", "términos", "condicion", "condiciones", "legal")


def pedir(url: str) -> tuple[int | None, str, bytes, str]:
    """Devuelve (status, content-type, cuerpo, error)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "es-AR"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read(3_000_000), ""
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "") if e.headers else "", e.read(200_000), ""
    except Exception as e:  # red caída, DNS, timeout
        return None, "", b"", f"{type(e).__name__}: {e}"


def nombre_archivo(n: int, url: str, ctype: str) -> str:
    p = urllib.parse.urlparse(url)
    base = re.sub(r"[^a-zA-Z0-9]+", "_", (p.netloc + p.path + "_" + p.query)).strip("_")[:70]
    ext = ".json" if "json" in ctype else ".txt" if "text/plain" in ctype else ".html"
    return f"{n:02d}_{base}{ext}"


def links_terminos(html: str, base: str) -> list[str]:
    out = []
    for href, texto in re.findall(r'<a[^>]+href="([^"#]+)"[^>]*>(.*?)</a>', html, re.S | re.I):
        t = (href + " " + re.sub(r"<[^>]+>", " ", texto)).lower()
        if any(p in t for p in PALABRAS_TERMINOS):
            url = urllib.parse.urljoin(base, href)
            host = urllib.parse.urlparse(url).netloc
            if host.endswith("laanonima.com.ar") or host.endswith("laanonimaonline.com"):
                out.append(url)
    return list(dict.fromkeys(out))[:MAX_TERMINOS]


def main() -> int:
    SALIDA.mkdir(exist_ok=True)
    resumen = []
    pendientes = ROBOTS + INICIOS + BUSQUEDAS
    vistos: set[str] = set()
    n = 0
    while pendientes:
        url = pendientes.pop(0)
        if url in vistos:
            continue
        vistos.add(url)
        n += 1
        status, ctype, cuerpo, error = pedir(url)
        texto = cuerpo.decode("utf-8", "replace")
        archivo = ""
        if cuerpo:
            archivo = nombre_archivo(n, url, ctype)
            (SALIDA / archivo).write_bytes(cuerpo)
        precios = len(re.findall(r"\$\s?\d", texto))
        linea = (f"{n:02d} | {status or 'sin respuesta'} | {ctype[:30]:30} | "
                 f"{len(cuerpo):>8} bytes | {precios:>4} precios con $ | {url}"
                 + (f" | {error}" if error else ""))
        print(linea)
        resumen.append(linea)
        if url in INICIOS and status == 200:
            pendientes += [u for u in links_terminos(texto, url) if u not in vistos]
        time.sleep(PAUSA_S)

    (SALIDA / "resumen.txt").write_text("\n".join(resumen) + "\n", encoding="utf-8")
    print(f"\nListo. Archivos en {SALIDA}")
    print("Mandá a Claude resumen.txt y los .html/.txt/.json de esa carpeta (sin comprimir).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
