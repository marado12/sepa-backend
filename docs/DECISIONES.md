# Supercomparador: cambios, decisiones e ideas pendientes

Registro de lo que se cambió y por qué. Arrancó el 22/12/2026 (una sesión larga con Claude).
Sirve para retomar el proyecto sin tener que reconstruir las conversaciones.

- Front: `marado12/sepa-frontend` (React + Vite, Vercel, superahorro.vercel.app)
- Back: `marado12/sepa-backend` (FastAPI, Render free)
- Forma de trabajo: cada cambio en una rama nueva y un PR; Santiago los revisa y los suma.
  Primero el backend, después el front (el front nuevo usa campos nuevos del back).

---

## 1. Cambios del 22/12/2026, en orden

| # | PRs | Qué cambió |
|---|-----|------------|
| 1 | back #2 · front #2 | Promos del sitio de cada súper solo si son de un banco del usuario. La canasta óptima (mezclando súper) se compara contra el mejor súper único. Radio por defecto 3 km. URL de la API en un solo lugar. |
| 2 | (en #2) | Lista sin categorías; alta con Producto / Marca / Cantidad. Promos de diciembre cargadas a mano con `vigente_hasta` 31/12. |
| 3 | back #3 · front #3 | Escáner de código de barras (`/api/producto-por-ean`, solo cadenas VTEX; Coto no). |
| 4 | back #4 | API cerrada: las rutas que escriben o pesan piden header `X-Admin-Token` (variable `ADMIN_TOKEN` en Render). Lectura y `/api/comparar` siguen abiertas. |
| 5 | back #5 · front #4 | Sugerencias al escribir desde precios online; editar tocando la fila. |
| 6 | back #6 · front #5 | Sugerencias en paralelo con foto y precio por súper; responde a los ~1,8 s y completa en segundo plano. |
| 7 | front #6 | Arreglo de página en blanco al editar (se había borrado `MarcasInput`). |
| 8 | front #7 | Se sacó el selector de provincia: solo se compara cerca de la ubicación. "Editar lista de supermercado". |
| 9 | front #8 · #9 · #10 | Producto puntual (sugerencia o escáner) cuenta unidades, no gramos. Mismo formulario para agregar y editar. |
| 10 | back #7 · front #11 | Bancos guardados en el celular (localStorage) y "mejor día de la semana". |
| 11 | front #12 | Lista nueva arranca con 3 productos de ejemplo (leche, yerba, arroz) en vez de 20. |
| 12 | front #13 | Insignias propias (siglas y color) para súper y bancos. |
| 13 | back #8 · front #14 | Escáner como botón propio en el inicio, con precio por súper y "agregar a mi lista"; lista más arriba; emoji por producto. |
| 14 | back #9 · front #15 | Débito / crédito / dinero en cuenta y marca por banco. Promos de MODO valen para ~19 bancos adheridos (Provincia no). Letra chica por promo. |
| 15 | back #10 · front #16 | Hora argentina fija (UTC-3), feriados en que cierran (1/1, 1/5, 25/12), tope y día de las promos del sitio, Carrefour sin frescos, aviso de promos vencidas. |
| 16 | back #11 · front #17 | "Cualquier día": la app elige el día con más descuento para tu lista y compara ese día. Se sacó el "hasta X%" debajo de cada día. Varias tarjetas del mismo tipo por banco (ej. Visa y Mastercard de crédito). |
| 17 | front #18 · back #12 | Bancos y billeteras con su miniatura oficial: el ícono del sitio de cada uno, pedido por dominio al servicio de íconos de Google. ICBC, Credicoop y Personal Pay no publican ícono y siguen con siglas. Súper sin cambios (siglas). |
| 18 | back #13 | Registro: revisión de seguridad, clonado y monetización (sección 4). |
| 19 | back #14 · front #19 | "Mejor día" mira todos los súper: cada día, la compra más barata posible en un súper o repartida en dos, cada parte con la mejor promo del usuario. El chip "Mejor día" va primero en "¿Cuándo vas a ir?" y el bloque sube al tope de resultados. |
| 20 | front #20 · back #16 | Se sacó el campo Marca del alta. La marca sale solo del producto elegido (sugerencia o escáner); lo escrito a mano o "Cualquier…" se compara de cualquier marca. |
| 21 | back #15 | Topes a las rutas abiertas: lista de hasta 50 productos, radio de 0,5 a 20 km, 20 comparaciones por minuto por IP (300 entre todos), límites para sugerencias y escáner, caché de 10 minutos por búsqueda en las tiendas, CORS solo para la app, sus vistas previas y localhost (`limites.py`). |
| 22 | back #17 · front #21 | Bancos nuevos: Hipotecario y Comafi (ven las promos de MODO), Tarjeta Cencosud y Brubank (sin promo confirmada en diciembre). ICBC, Credicoop, Personal Pay, Hipotecario y Brubank con el ícono oficial de su app; Comafi con el de su sitio; Tarjeta Cencosud con siglas. |
| 23 | front #22 | Súper con su logo oficial: el ícono del sitio de cada cadena (las 7 lo publican), igual que los bancos. Si no carga, siglas. |
| 24 | back (rama `claude/promos-archivo-enero`) | Promos manuales fuera del código: `data/promos.json`, que el backend lee al arrancar (`promos_archivo.py`). Mismo comportamiento que antes. Enero relevado el 22/12: solo la de Coto con MODO está confirmada; las otras de MODO quedan cargadas sin confirmar. |
| 25 | front (rama `claude/metricas-uso`) | Métricas de uso con PostHog (ya estaba instalado y mandaba 3 eventos de comparación). Ahora todo en `src/metricas.js`: sin cookies, sin autocaptura ni grabación, sin identificar a nadie. Eventos nuevos: búsquedas (qué se escribe y si aparece algo), escaneos, lista guardada, bancos elegidos, compartir y pantallas abiertas. Se ven en eu.posthog.com. |
| 26 | front (rama `claude/politica-privacidad`) | Política de privacidad corta en la app (`PrivacidadScreen.jsx`), con link al pie del inicio y link directo `/#privacidad`. Falta poner el mail de contacto (`MAIL_CONTACTO`). |
| 28 | back (rama `claude/test-resiliencia-hora-ar`) | `test_resiliencia.py` usaba la hora UTC y fallaba de 21 a 24 de Argentina. Ahora usa la misma hora que `main.py` (`_ahora()`, UTC-3). También el chequeo `python promos_archivo.py`, que usaba `date.today()`. La app ya vencía las promos a medianoche argentina (`_promos_vigentes` usa `_hoy()`). |
| 29 | back (rama `claude/sugerencias-conexiones`) · front (rama `claude/sugerencias-y-bancos`) | Lo que notó Santiago probando con gente (26/12). **Sugerencias más rápidas:** el back reusa las conexiones a los súper (`fuentes._get`, una sesión compartida sin cookies) en vez de abrir una conexión nueva por consulta; el front guarda también las respuestas parciales para filtrar al instante mientras se tipea, no pide dos veces el mismo texto a la vez y deja de buscar cuando la lista está cerrada (antes, al elegir una sugerencia, se buscaba el nombre completo). **Bancos:** "Promos disponibles" pasó a "Tus promos con …": solo las que sirven con lo marcado (medio, marca, MODO), las de hoy primero, las 3 mejores en una línea; el detalle completo queda en "Ver detalle". Débito / Crédito / Dinero en cuenta se ven como casillas y hay una guía arriba de la lista. Sin medir en vivo cuánto baja la demora. |

## 2. Decisiones (y por qué)

**Promos y bancos**
- Las promos bancarias **no se acumulan**: se aplica la que da más ahorro real, con tope incluido.
- Si el sitio del súper publica una promo y es de un banco del usuario, **le gana a la cargada a mano** (es el dato vigente). Una del sitio de otro banco no tapa la del usuario.
- Un teaser del sitio sin día escrito vale **solo hoy**.
- Las promos de MODO se cargan una vez con la lista de bancos adheridos, no como "BNA".
- Sin marca de tarjeta elegida, la promo se cuenta (y la app avisa que verifique). Con marcas elegidas, sirve si **alguna** coincide.
- Promos "solo productos seleccionados" (ej. Coto con MODO) se muestran pero **no se restan del total**.
- Carrefour: las promos excluyen frescos; la base y la compra mínima se calculan sin carnicería, frutas y verduras (por palabra en el nombre).
- Promos cargadas a mano con fecha de vencimiento; vencidas no cuentan y la app avisa.
- Promos cargadas a mano en `data/promos.json`, no en el código (22/12). Una promo que todavía no se publicó se deja con `"confirmada": false`: queda preparada pero no se descuenta. Nunca se carga una promo de un mes sin ver sus bases.

**Cómo cargar las promos de un mes** (`data/promos.json` en sepa-backend)
1. Mirar las bases de cada promo: MODO (modo.com.ar/promos, abrir cada súper y "Ver términos y condiciones": la vigencia que vale es la de las bases, no la del listado), Carrefour (carrefour.com.ar/descuentos-bancarios) y las notas del mes de Calcular Sueldo para Día, Cuenta DNI y el resto.
2. Si una promo sigue igual: cambiar su `vigente_hasta` (formato AAAA-MM-DD).
3. Si es nueva: copiar una parecida y cambiar nombre, `banco`, `descuento_pct`, `tope_reintegro`, `compra_minima`, `cadenas_aplica`, `dias_semana` (lunes..domingo) y fechas. Las de MODO llevan `"modo": true` y nada de banco ni bancos.
4. Las preparadas sin confirmar: revisar los datos contra las bases y pasar `"confirmada"` a `true`.
5. Anotar la fuente en `"_fuente"` (o en `_fuentes`, arriba) y la fecha en `_actualizado`.
6. Probar: `python promos_archivo.py` (dice qué está mal y en qué promo) y `python test_promos_archivo.py`.
7. Rama nueva y PR; al sumarlo a main, Render redespliega solo. Las vencidas no hace falta borrarlas.

**Fechas**
- Todo en hora argentina fija (UTC-3), no la del servidor (Render está en UTC).
- 1/1, 1/5 y 25/12 son días cerrados: no se ofrecen y el mejor día los saltea.
- El mejor día usa los precios de hoy; lo que cambia de un día a otro son las promos.
- Solo compite un súper que tenga **todos** los productos de la lista (si no, gana el que tiene menos).
- Mejor día (22/12, 5ta vuelta): por día se busca la compra más barata mirando **todos** los súper cercanos, en uno solo o repartida en **hasta 2**. Repartir solo gana si ahorra **$1.000 o más** contra el mejor súper único de ese día (por menos no vale el segundo viaje). Cada parte usa la mejor promo del usuario en ese súper, con su compra mínima y su tope. Límite conocido: si el tope de una promo es por banco y por mes, dos súper con el mismo banco el mismo día podrían pasarse del tope; no se modela.

**Producto y pantalla**
- Sin cuenta de usuario: lista y bancos se guardan en el navegador (localStorage).
- Solo comparar cerca (GPS). Sin selector de provincia.
- Marca: con las sugerencias, el producto elegido ya trae su marca y el campo Marca perdió sentido. Se pensó dejarlo detrás de un "Elegir marca" opcional para lo genérico, pero **el 22/12 Santiago prefirió sacarlo del todo**. El back sigue aceptando `marcas_aceptadas` y el front lo manda solo con la marca del producto elegido.
- Logos de súper: primero insignias propias; **el 22/12 Santiago eligió los logos oficiales**: el ícono del sitio de cada cadena, por dominio (`DOMINIOS_CADENAS` en `Insignias.jsx`). Si no carga, siglas. Mismo riesgo de marcas que los bancos.
- Logos de bancos: primero insignias propias; **el 22/12 Santiago decidió usar las miniaturas oficiales** sabiendo el riesgo (son marcas de terceros; si la app se hace pública, revisar permisos). Se usa el ícono que cada banco publica en su sitio (tabla de dominios en `src/components/Insignias.jsx` del front). Los que no publican uno (ICBC, Credicoop, Personal Pay, Hipotecario, Brubank) usan el ícono oficial de su app, guardado en `public/logos/bancos/` a 96 px (22/12, 5ta vuelta). Si no carga, siglas.
- Nada copiado de SuperFacil (se usó solo como referencia de funciones).
- El número de promos debajo de cada día se sacó (no decía nada); después también el "hasta X%" (a Santiago no le gustaba). Lo reemplaza "Cualquier día".

**Métricas de uso (22/12)**
- Se usa PostHog (ya estaba en el front, plan gratis, servidores en la UE). Nada en el backend: Render free pierde la memoria y no tiene disco.
- Anónimo: sin cuentas, sin `identify`, sin cookies; nunca se manda la ubicación ni la lista entera. Del buscador va el texto recortado (sin números largos).
- Opcional, en PostHog: "Discard client IP data" para no guardar la IP (se pierde la ciudad).

**Seguridad y operación**
- `ADMIN_TOKEN` vive solo en Render. Nunca se escribe en el repo ni en el chat.
- `requirements.txt` no lleva pytest ni httpx (RAM de Render free).
- Los tests son scripts sin red que corre la CI (`.github/workflows/tests.yml`), no pytest.

## 3. Ideas y pendientes

**Urgente**
- **Promos de enero** (relevado el 22/12): lo único confirmado es MODO 25% martes en Coto (productos seleccionados, hasta 28/02/27). Las bases de MODO de Chango Más, Día, Vea, Jumbo y Disco dicen hasta el 31/12/2026 (el listado de MODO las muestra hasta marzo, pero eso no son las bases): quedan en `data/promos.json` con `"confirmada": false`. Carrefour, Cuenta DNI, Día, Mercado Pago, Personal Pay, Naranja X, Credicoop, Ciudad y Supervielle: nada publicado de enero todavía. Revisar el 4/1 (recordatorio) y confirmar o cargar.

**Ideas charladas, sin hacer**
- Logos de bancos: revisar permisos de marca antes de un lanzamiento público. Los íconos dependen del servicio de íconos de Google; si deja de andar, quedan las siglas.
- ~~Promos en un archivo editable (JSON/planilla) en vez de dentro de `main.py`.~~ **Hecho el 22/12** (fila 24). Sigue siendo un deploy (subir el JSON a main), pero sin tocar código.
- "Te faltan $X para la promo" (los mínimos de MODO son de 75 a 100 mil).
- Botón "no es este producto" para corregir coincidencias malas.
- Vista previa de la lista.
- Descuentos día por día (vista de ofertas por súper).
- Escanear el ticket y guardar la compra.
- Plan de lanzamiento.
- Catálogo de nombres local para sugerencias instantáneas, si siguen lentas.
- Promo Banco Patagonia plan sueldo: no se calcula.

**Cadenas y bancos (22/12)**
- En Junín el catálogo de sucursales solo tiene Día, Vea y Chango Más cerca.
- **La Anónima** no está y por ahora no se puede sumar: su tienda online no es VTEX (plataforma propia) y le contesta "403 Forbidden" a un navegador en la nube, así que lo más probable es que también rechace a Render. Sin ver el sitio no se puede armar la fuente de precios. Alternativas: los precios del SEPA (que la incluye, pero hoy Render no lo puede bajar) o probar desde una PC con IP de casa.
- **Jumbo y Disco** tienen precios, pero no están en `data/sucursales.csv`, así que nunca se consultan (`INCLUIR_CADENAS_SIN_GEO=0`). Para sumarlos hace falta el parquet de sucursales del SEPA (`scripts/generar_sucursales.py`). En Junín no hay.
- Bancos sumados el 22/12: Hipotecario y Comafi (ven las promos de MODO), Tarjeta Cencosud y Brubank (sin promo confirmada en diciembre: se cargan en `data/promos.json` cuando haya).

**Deuda técnica**
- `main.py` tiene ~4.000 líneas: partirlo en módulos (promos, comparar, sugerencias).
- Precios manuales en `/tmp`: se borran cuando Render reinicia.
- Archivos viejos sueltos: `a.py`, `test.py`, `railway.toml`; campo `ranking` deprecado.
- Workflow "probe catálogo" desactivado por GitHub el 19/12 (60 días sin actividad).
- Cold start de Render free (el primer pedido tarda).
- Nada de esto se probó en un celular real con cámara ni contra todas las tiendas en vivo.

## 4. Seguridad, clonado y monetización (revisión del 22/12)

Solo análisis, sin cambios de código. Revisado sobre `main` (back 2fd21cf, front 68988d8).

**Seguridad (visto en el código)**
- Sin claves en los repos ni en el bundle del front: solo está la URL de la API. `ADMIN_TOKEN` se compara con `secrets.compare_digest`.
- **Riesgo principal:** `/api/comparar` está abierto y sin topes: la canasta no tiene límite de productos, `radio_km` no tiene máximo, no hay límite de pedidos por IP y las búsquedas online no se guardan en caché. Cada producto consulta 6 a 8 tiendas. Alguien puede tumbar Render free o hacer que las cadenas bloqueen la IP de Render para todos. `/api/buscar-productos` (16 hilos) y `/api/producto-por-ean` también están abiertos. Arreglo sugerido antes de compartir la app: tope de productos y de radio, límite por IP y caché corto por búsqueda. **Hecho el 22/12** (fila 21 de la tabla); el límite por IP se puede esquivar inventando el header X-Forwarded-For, por eso hay además un límite global.
- CORS acepta cualquier origen (`allow_origins=["*"]`): otro sitio puede usar la API desde el navegador de sus visitantes. Restringir al dominio propio es barato (no frena scripts de servidor). **Hecho el 22/12**: si el dominio cambia, sumarlo en la variable `CORS_ORIGENES` de Render o en `main.py`.
- Rutas de diagnóstico y `/outliers` abiertas: riesgo bajo (lista fija de destinos, sin SSRF).
- Los logos de bancos se piden al servicio de íconos de Google desde el navegador del usuario: Google ve la IP y los dominios pedidos.

**Qué datos toca la app (revisado el 22/12 para la política de privacidad)**
- Ubicación: el navegador la da al comparar y va en el cuerpo de `/api/comparar`. El backend solo la anota en el log en el camino SEPA (`_buscar_precios`), que hoy no se usa en Render.
- Lista, historial (últimas 5) y bancos: `localStorage` del navegador. Viajan al backend al comparar; el backend no los guarda.
- Escáner: la cámara se lee en el navegador (`@zxing/browser`); al backend va solo el número (`/api/producto-por-ean`).
- El log de acceso de uvicorn en Render guarda la IP real y la URL de cada pedido, o sea lo escrito en el buscador y los códigos escaneados (visto en los logs de Render). Si se quiere evitar, se puede apagar con `--no-access-log` en el comando de arranque (no hecho).
- PostHog: ver fila 25. Logos: Google ve la IP. Compartir: la lista va en el hash del link.

**Clonado**
- Los dos repos son **públicos**: se copian en minutos, promos incluidas, y un clon podría usar este backend.
- Lo que protege de verdad: promos curadas al día, marca y velocidad de mejora. Pasar los repos a privados es decisión de Santiago (no se tocó).

**Críticas nuevas**
- ~~No hay métricas de uso~~. *Corrección:* PostHog ya estaba en el front y medía las comparaciones; el 22/12 se sumaron búsquedas, escaneos y más (fila 25).
- El precio online de cada cadena puede no ser el de la góndola de la sucursal cercana (inferido, sin verificar).
- Depende de consultar los sitios de las cadenas: pueden cortarlo o sus condiciones pueden no permitirlo.
- ~~Usa ubicación: para publicarla hace falta una política de privacidad.~~ Hecha el 22/12 (fila 26).
- Dominio `vercel.app` y dos nombres (Supercomparador / superahorro).

**Monetización**
- Para empezar: **referidos de bancos y billeteras** ("con X ahorrarías $Y por mes"), marcados como publicidad para no perder neutralidad. Pide tráfico y acuerdos.
- Publicidad: paga poco en Argentina y empeora la app.
- Versión paga: difícil que alguien pague por esto.
- Datos agregados o productos destacados: piden mucho tráfico y tienen dudas legales por el origen de los precios.
- Antes de cobrar: sumar usuarios y una medición simple de uso.
