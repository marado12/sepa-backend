# sepa_backend

FastAPI + Pandas/PyArrow. Repo `marado12/sepa-backend`, desplegado en **Render plan free**.
Producción: https://sepa-backend-bk88.onrender.com

Leé primero el `CLAUDE.md` de la carpeta padre y `../CONTEXTO.md`.
Cambios, decisiones e ideas pendientes desde el 22/12/2026: `docs/DECISIONES.md`.

## Entorno

- **Python 3.11.9**, fijado en `.python-version`. **No lo subas.** Con el default de Render
  (3.14) el build de `pyarrow`/`pandas` falla: no hay wheels y compilar desde fuente muere.
- `venv/` está en la carpeta y en `.gitignore`. En Windows: `venv\Scripts\activate`.
- `requirements.txt` **no incluye pytest ni httpx** a propósito: son 512 MB de RAM en Render
  y todo lo que entra ahí se instala en producción.

## Comandos

```bash
uvicorn main:app --reload            # servidor local en :8000

# Los tests NO son pytest: son scripts con asserts. Se corren uno por uno.
python test_resiliencia.py
python test_fuentes.py
python test_sucursales.py
python test_precios_vtex.py
python test_promos_sitio.py
python test_medios_pago.py
python test_integracion_fuentes.py
python test_snapshot_catalogo.py     # ✏️ está en el CI (tests.yml): son 15 comandos fijos, sin pytest

python scripts/medir_vtex.py             # necesita red real (paginación, rate limit)
python scripts/snapshot_catalogo.py --probe
python tests/evaluar_matching.py         # corre el matcher real contra las fixtures
```

**No corras `pytest`** en esta carpeta: levantaría también `test.py`, un script viejo suelto
de la raíz que no es parte de la suite.

CI en `.github/workflows/tests.yml`, en cada push. Todos los tests corren **sin red**.
Además verifica dos invariantes: que `sucursales.py` cargue solo con stdlib, y que el catálogo
de sucursales tenga Vea a ~1,5 km de Junín (regresión del problema abierto #2).

## Mapa de archivos

| Archivo | Qué es |
|---|---|
| `main.py` | **3.603 líneas, ~164 KB.** La app entera: descarga del SEPA, matching, optimizador y los 20 endpoints. Es el archivo más pesado del proyecto — leé por partes, no entero. |
| `fuentes.py` | `FuenteVTEX`, `FuenteCoto`, `FuenteCompuesta`. Aislamiento de fallos por cadena. Acá vivían los 3 bugs de datos: **corregidos en el commit `4523893`, todavía sin verificar corriendo.** Los comentarios del archivo documentan cada fix y por qué — leelos antes de tocarlo. |
| `precios_vtex.py` | Matching y traducción a la forma que consume el optimizador. `UMBRAL_MATCH = 0.45`. |
| `sucursales.py` | `cadenas_cerca(lat, lon, radio)`. **stdlib puro, sin pandas — el CI lo verifica.** Existe para sobrevivir a que el pipeline de parquet esté roto. No le agregues imports pesados. |
| `promos_sitio.py` | Parseo de promos bancarias desde los Teasers. |
| `promos_archivo.py` + `data/promos.json` | Promos bancarias cargadas a mano (antes `PROMOS_DEFAULT` en main.py). Se editan en el JSON; `python promos_archivo.py` lo valida. Solo stdlib. |
| `medios_pago.py` | Qué promos puede usar el usuario según banco, débito/crédito/dinero en cuenta y marca; las de MODO valen para cualquier banco adherido (`BANCOS_MODO` en main.py). Solo stdlib. |
| `outliers.py` | Detección de precios anómalos. |
| `data/sucursales.csv` | 2.162 sucursales con lat/lon. El catálogo congelado. |
| `tests/fixtures/*.json` | **Respuestas reales** de las 5 cadenas. Usalas: las fixtures inventadas son las que dejaron pasar el bug de los Teasers. |
| `a.py`, `test.py`, `railway.toml` | Residuos. `a.py` son 13 bytes de una sesión de debug; `railway.toml` es de antes de migrar a Render. Se pueden borrar. |

### Funciones que importan en `main.py`

- `_buscar_precios()` — camino SEPA (parquet).
- `_resolver_precios()` / `_get_fuente_online()` / `_cadenas_a_consultar()` — camino online.
- `_analizar()` y `_canasta_optima()` — **el optimizador. Ítem 1.1 del roadmap, con sospecha
  de bug previa.** Se dejaron intactos a propósito mientras se sumaba la fuente online, para
  poder atribuir una regresión. No los toques mezclados con otra cosa.
- `_score_cantidad()`, `_extraer_cantidades_desc()`, `_a_base()` — normalización de cantidades.

## Contrato entre fuentes y optimizador

`precios_vtex.buscar_precios_online()` devuelve **exactamente** la misma forma que
`_buscar_precios()`:

```python
{ (cadena, producto): {"precio_min": float, "precio_por_100u": dict | None} }
```

Por eso el optimizador no se tocó al sumar la fuente online. **Si cambiás esta forma,
cambiás las dos rutas a la vez** — es el punto de acople del backend.

✏️ **Tarea 26 (18/09): la ruta online suma dos campos opcionales.** `envases` es cuántas veces
se cobra `precio_min` (los envases enteros que cubren lo pedido; `cantidad` queda como lo
pedido) y `sin_elegible` marca la fila en la que ningún candidato puede contestar lo pedido:
queda fuera del total y del %, pero sigue votando en la mediana. Una entrada sin `envases`
—la ruta SEPA, un precio manual— se cobra `precio_min × cantidad`, como siempre
(`main._envases`, `main._en_el_total`). ✏️ ~~`_canasta_optima` no los lee.~~ **Desde `d2ca8c5` (19/10) sí:**
`_canasta_optima` cobra `precio × envases`, saltea las filas `sin_elegible` (vía `_en_el_total`), elige la cadena
por subtotal, calcula el ahorro entre subtotales y cada ítem trae un campo nuevo, `envases`. En `precios_vtex.py`
el representante por cadena ordena por `(elegible, puntaje, −costo)`, con costo = `precio × envases` (antes
`−precio`). Tests: T1–T7 en `test_envases.py` y T8–T9 en `test_precios_vtex.py`, los dos en la CI. Sobre la
captura del 18/10 el total pasa de $75.676 a $79.576 y ninguna cadena cambia. `CANASTA_DEFAULT` sigue por
unidades. Deuda: la mutación M3 cae por `TypeError` y no por la aserción; el cambio de clave no movió ninguno
de los 59 representantes de la captura (0 de 59), así que solo lo prueban T8 y M6.

## Promos del sitio y bancos del usuario (22/12)

`comparar` filtra las promos de los Teasers con `promos_sitio.filtrar_para_usuario()` antes de
pasarlas a `_analizar` y `_fichas`: una promo con banco cuenta solo si el usuario eligió ese banco;
una sin banco cuenta siempre. La precedencia "el sitio le gana a lo manual" sigue igual, pero rige
entre las promos que el usuario puede usar. `promos_sitio` en la respuesta sigue trayendo todas.
`test_integracion_fuentes.test_promo_del_sitio_le_gana_a_la_hardcodeada` elegía solo Banco Nación y
esperaba el 10% de Galicia: era el bug, ahora elige los dos bancos.

`optimo.comparacion` (`_comparar_con_un_solo_super`): el mejor súper que tiene todos los productos
del óptimo, con su `total_final` con promo, y `ahorro_dividiendo` = ese total − `total_optimo`.
`conviene_dividir` es True solo si dividir ahorra y el óptimo usa más de un súper. Es None si ningún
súper tiene todo. Tests: `test_promos_usuario.py`, en la CI.

## Tabla de promos manual (22/12)

✏️ **Desde la 6ta vuelta (22/12) la tabla vive en `data/promos.json`** y `main.PROMOS_DEFAULT` se arma al arrancar con `promos_archivo.cargar()`. Cómo editarla: arriba del JSON y en `docs/DECISIONES.md`. Si el archivo está roto, el backend arranca sin promos manuales (y avisa); la CI lo frena antes (`test_promos_archivo.py`).

`PROMOS_DEFAULT` se rehízo con las promos de diciembre 2026 (fuentes en el comentario de la tabla).
Cada promo trae `vigente_hasta` y `_promos_vigentes()` saca las vencidas en todos los lugares que
leen la tabla: una tabla vieja deja de prometer descuentos en vez de inventarlos. `compra_minima`
hace que `_analizar` no aplique la promo debajo de ese total. Hay que recargarla cada mes; los tests
de integración usan una tabla fija (`PROMOS_FIJAS`) para no depender del mes.

## Sugerencias de la canasta (22/12)

`GET /api/buscar-productos` probaba solo el SEPA, que en Render no baja: las sugerencias salían
siempre vacías. Ahora, si el SEPA no trae nada, `_sugerencias_online()` busca en las tiendas
online (VTEX + Coto, 12 productos por cadena, timeouts de 3+5 s, sin reintentos) y agrupa por
nombre normalizado: `nombre`, `marca`, `ean`, `precio_desde`, `cadena_mas_barata`, `cadenas`,
`variantes` (= en cuántos súper está) y `unidad_medida`. La respuesta suma `fuente`
(`sepa`|`online`). Caché en memoria por texto normalizado, 30 min, 300 entradas; un vacío por
red caída no se guarda. Con `FUENTE_PRECIOS=sepa` no se consulta la fuente online.
Test: `test_sugerencias.py`, en la CI.

**Segunda vuelta (22/12):** la lista tardaba varios segundos porque `FuenteCompuesta` esperaba
al súper más lento y Coto iba después de VTEX. Ahora `_sugerencias_online` lanza una tarea por
súper en un pool propio (16 hilos) y contesta con lo que llegó en `SUGERENCIAS_ESPERA_S`
(1,8 s, variable de entorno). Si faltó alguno, `completo: false`; los que faltan terminan en
segundo plano y `_cerrar_sugerencias` guarda el resultado entero en el caché. Dos pedidos del
mismo texto mientras busca comparten las tareas (`_sugerencias_en_curso`). Cada sugerencia suma
`imagen` (nuevo campo opcional de `Oferta`: `items[0].images[0].imageUrl` en VTEX,
`product.mediumImage.url` en Coto) y `precios` (súper -> precio, del más barato al más caro).

## Variables de entorno

| Variable | Default | Para qué |
|---|---|---|
| `FUENTE_PRECIOS` | `auto` | `sepa` \| `online` \| `auto`. Con `sepa` el comportamiento es idéntico al de antes del multi-fuente (hay un test que lo verifica). **Es el rollback: una variable, sin deploy.** |
| `INCLUIR_CADENAS_SIN_GEO` | `0` | Jumbo y Disco no están en `sucursales.csv`. Con `1` se consultan igual — recomendar un Jumbo a 200 km rompe la promesa del producto, por eso está en `0`. |
| `CACHE_DIR` | `/tmp/sepa_cache` | Efímero en Render. |
| `PRECIOS_MANUALES_PATH` | `$CACHE_DIR/precios_manuales.json` | |
| `SUCURSALES_PATH` | `data/sucursales.csv` | |
| `PROMOS_PATH` | `data/promos.json` | Promos bancarias cargadas a mano. |
| `SEPA_MAX_REINTENTOS` | `3` | |
| `SEPA_BACKOFF_BASE_S` | `30` | |
| `SEPA_FALLBACK_MAX_DIAS` | `7` | Cuántos días atrás buscar un parquet usable. |

## Render plan free: lo que condiciona el diseño

- 512 MB de RAM. Es la restricción que más aprieta.
- Se duerme a los 15 min sin tráfico; despertar tarda ~1 min y **pierde `/tmp`**.
- **No soporta discos persistentes** (eso es de planes pagos). Cualquier persistencia tiene
  que ser externa. No es opinable.
- El Postgres free de Render **expira a los 30 días**. Si alguna vez hace falta DB, mirá
  Neon o Supabase.

## Endpoints

```
GET    /                                   Health check
GET    /api/status                         Estado del caché + último error/intento
POST   /refresh                            Dispara la descarga del SEPA (async)
POST   /api/precargar/{dia}
GET    /api/canasta/default
GET    /api/cadenas
GET    /api/dias
GET    /api/bancos?cadenas=
GET    /api/buscar-productos?q=&limite=     SEPA o, si no hay, tiendas online (22/12)
POST   /api/comparar                       El endpoint principal
GET    /api/precios-manuales
POST   /api/precios-manuales
DELETE /api/precios-manuales?cadena=&producto=
GET    /api/diagnostico-sucursales?lat=&lon=&radio_km=
GET    /api/diagnostico-cencosud
GET    /api/diagnostico-zip?dia=&n_inner=
GET    /api/diagnostico-red
GET    /outliers · /outliers/cadenas · /panel/outliers
```

Los endpoints de diagnóstico del SEPA devuelven **503** si el caché del día no está cargado:
`POST /refresh` primero y esperar a que `/api/status` diga `listo: true`.

🔒 **Rutas de administración (T.1, 22/12/2026).** `POST /refresh`, `POST /api/precargar/{dia}`,
`POST`/`DELETE /api/precios-manuales` y `GET /api/diagnostico-zip` piden el header
`X-Admin-Token` con el valor de la variable de entorno `ADMIN_TOKEN` (401 si falta o no coincide).
Sin `ADMIN_TOKEN` configurada quedan cerradas para todos (503). El resto de la API sigue pública.
Test: `test_admin.py`.
