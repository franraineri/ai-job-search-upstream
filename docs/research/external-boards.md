# Fuentes externas de trabajo IT remoto: investigación

Fecha de verificación: 2026-12-31. Cada dato lleva una marca de origen:

- **[V]** verificado en esta sesión con una petición real o con el texto oficial.
- **[NV]** no verificado. Proviene de documentación que no pude descargar o de memoria. Hay que confirmarlo antes de usarlo.

## Resumen y decisiones que necesito de vos

| Fuente         | Acceso permitido                                                         | Postulación que soporta | Veredicto                                                              |
|----------------|--------------------------------------------------------------------------|-------------------------|------------------------------------------------------------------------|
| HN freelancer  | API pública Firebase/Algolia, sin límite documentado [V]                 | `draft_message`         | Viable técnicamente, pero el hilo ya no existe y casi no tiene ofertas |
| Reddit         | Solo API oficial con OAuth. `robots.txt` bloquea todo lo demás [V]       | `draft_message`         | Viable con cuenta de desarrollador. Choca con la regla de red del repo |
| Freelancer.com | Los términos prohíben cualquier acceso automatizado, incluida la API [V] | `draft_proposal`        | **Bloqueado** sin permiso escrito de Freelancer                        |
| Workana        | Los términos prohíben rastreo y extracción. Cloudflare devuelve 403 [V]  | `draft_proposal`        | **Bloqueado** para descubrimiento automático. Solo modo "pegar texto"  |

Frenos según tus instrucciones ("si algo choca con los términos de uso, frená y preguntame"):

1. **Freelancer.com.** Cláusula 33 de su User Agreement: prohíbe "robot, spider, scraper or other automated means to access the Website via any means, including [...] our API [...] without our express written permission". No se puede construir un adaptador de descubrimiento sin ese permiso.
2. **Workana.** Sus términos prohíben "utilizar un robot, araña web, procesos manuales y/o automáticos o dispositivos para realizar minería de datos, rastreos, extraer información o indexar el Sitio". Además la web responde 403 de Cloudflare a una petición simple.
3. **HN.** El hilo "Freelancer? Seeking freelancer?" dejó de publicarse. El último es de octubre de 2025. La búsqueda en Algolia no devuelve ninguno posterior, y los hilos de octubre a diciembre de 2026 de la cuenta `whoishiring` son solo "Who is hiring?" y "Who wants to be hired?". Dentro del hilo de septiembre de 2025 hubo 2 ofertas de empleadores sobre 136 comentarios, y en el de octubre de 2025 hubo 0 sobre 115. La hipótesis inicial "HN primero" no se sostiene.
4. **Reddit.** Chocan dos reglas: el repo exige que todo GET externo pase por `tools.net.get_with_retry`, y el token OAuth de Reddit se obtiene con un POST (`/api/v1/access_token`). `praw` hace sus propias peticiones y salta ese gateway.

Las preguntas concretas para vos están al final, en "Decisiones pendientes".

## Hallazgos por fuente

### 1. Hacker News ("Freelancer? Seeking freelancer?")

| Tema                 | Hallazgo                                                                                                                                                                                                                                                                      |
|----------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Acceso técnico       | API oficial Firebase `https://hacker-news.firebaseio.com/v0/item/<id>.json`, "There is currently no rate limit" [V]. Búsqueda por Algolia `https://hn.algolia.com/api/v1/search_by_date` e `items/<id>` [V, ya usado por `ingest_boards.fetch_hackernews`]. Sin autenticación |
| `robots.txt`         | `news.ycombinator.com` declara `Crawl-delay: 30` y bloquea rutas de acción (`/reply`, `/vote`, ...). Aplica al HTML, no a las APIs [V]. `hn.algolia.com/robots.txt` devuelve 404 [V]                                                                                          |
| Términos de uso      | No encontré términos específicos de la API más allá del README oficial [NV]. Lectura: permitida. Escribir (comentar, mensajes) no es posible por API y el repo lo prohíbe igual                                                                                               |
| Estructura del dato  | `id`, `author`, `created_at`, `text` (HTML), `children`, `parent_id`, `story_id`, `title` [V]. No hay título, país, presupuesto ni tipo de contrato estructurados: todo vive en el texto libre                                                                                |
| Cómo se postula      | Email o enlace dentro del texto, o email en el campo `about` del perfil del autor (`/v0/user/<id>.json`) [V: varios comentarios dicen "Email and portfolio in HN bio"]                                                                                                        |
| Acción soportada     | `draft_message` (email o respuesta escrita). Nunca se envía                                                                                                                                                                                                                   |
| Pago estructurado    | No. Solo 1 de 2 ofertas de empleador del hilo de septiembre de 2025 mencionaba dinero [V]                                                                                                                                                                                     |
| Librerías            | Ninguna necesaria. `requests` vía `tools.net` alcanza                                                                                                                                                                                                                         |
| Proyectos existentes | No evalué ninguno: el repo ya tiene el cliente Algolia                                                                                                                                                                                                                        |
| Riesgos              | Prompt injection en comentarios (texto de terceros). Datos personales: emails y nombres de usuario. Bajo riesgo de baneo                                                                                                                                                      |

Medición del hilo "Freelancer? Seeking freelancer?" [V]:

| Hilo            | Comentarios raíz | `SEEKING WORK` (candidatos) | `SEEKING FREELANCER` (ofertas) |
|-----------------|:----------------:|:---------------------------:|:------------------------------:|
| Septiembre 2025 |       136        |             126             |               2                |
| Octubre 2025    |       115        |             108             |               0                |

El 93 % de los comentarios son freelancers que se ofrecen, no empleadores. Alternativa con datos reales: el hilo "Who is hiring?" (461 comentarios en octubre de 2025 [V]) que `ingest_boards.py` ya procesa. Se puede filtrar por `contract`, `freelance` o `contractor` en vez de crear un adaptador nuevo.

### 2. Reddit (r/forhire, r/hireaprogrammer, r/remotejs)

| Tema                 | Hallazgo                                                                                                                                                                                                                                                                                                                        |
|----------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Acceso técnico       | `https://www.reddit.com/robots.txt` dice `User-agent: * / Disallow: /` [V]. Una petición `curl` sin cuenta recibe "blocked due to network policy" [V]. La única vía permitida es la Data API oficial con OAuth (`oauth.reddit.com`) y User-Agent descriptivo propio                                                             |
| Límites              | Reddit "may set and enforce limits [...] in our sole discretion" (Data API Terms 2.9) [V]. La cifra de 100 consultas por minuto por cliente OAuth no pude confirmarla: la wiki oficial devolvió 403 [NV]                                                                                                                        |
| Términos de uso      | Data API Terms, revisión del 2026-07-20 [V]. Licencia revocable. Prohíbe: superar límites, ocultar el User-Agent, usar la API para spam, retener datos más allá del caso de uso aprobado, entrenar modelos con el contenido. El uso comercial exige acuerdo aparte (3.1). Al terminar, hay que borrar lo almacenado (sección 6) |
| Estructura del dato  | `title`, `selftext`, `author`, `created_utc`, `link_flair_text` (por ejemplo `Hiring`), `permalink`, `url`, `score`, `subreddit` [NV: campos del objeto Submission de Reddit]. País, presupuesto y tipo: solo en texto libre                                                                                                    |
| Cómo se postula      | Mensaje privado al autor o comentario en el hilo. Las reglas de r/forhire piden que `[HIRING]` indique el pago [NV: no pude abrir las reglas]                                                                                                                                                                                   |
| Acción soportada     | `draft_message`                                                                                                                                                                                                                                                                                                                 |
| Pago estructurado    | No. Aparece en el texto cuando el autor lo escribe                                                                                                                                                                                                                                                                              |
| Librerías            | Ver tabla de librerías                                                                                                                                                                                                                                                                                                          |
| Proyectos existentes | La búsqueda en GitHub (`reddit forhire jobs scraper`) devolvió 0 repos [V]. Nada que reutilizar                                                                                                                                                                                                                                 |
| Riesgos              | Baneo permanente de la cuenta de desarrollador por exceso de uso (3.2) [V]. Obligación de borrar contenido guardado al revocarse el acceso (6) [V]. Prompt injection en posts. Nombres de usuario como dato personal                                                                                                            |

Punto abierto: los términos hablan de "App" con usuarios finales. Un uso personal de lectura es el caso más cercano a lo permitido, pero no hay una cláusula explícita para él. Para uso personal y no comercial el riesgo es bajo. Aun así, lo dejo marcado como decisión tuya.

### 3. Freelancer.com

| Tema                 | Hallazgo                                                                                                                                                                                                                                                                                          |
|----------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Acceso técnico       | API REST oficial 0.1 con OAuth2 (`developers.freelancer.com`). Mi lector no pudo abrir el portal (404 y página vacía), así que **no pude verificar endpoints ni límites** [NV]. El SDK oficial confirma OAuth2, búsqueda de proyectos, creación de bids y un sandbox `freelancer-sandbox.com` [V] |
| `robots.txt`         | Bloquea `/sellers/placebid.php*`, `/jobs/?*`, `/find/*`, `/work/*`, `/ajax/` (con excepciones) y varios bots de IA (`GPTBot`, `ClaudeBot`, `CCBot`) [V]                                                                                                                                           |
| Términos de uso      | Cláusula 33 [V]: prohíbe cualquier "robot, spider, scraper or other automated means to access the Website via any means, including [...] our API [...] without our express written permission". También prohíbe copiar contenido sin permiso y saltar las exclusiones de robots                   |
| Estructura del dato  | Según el SDK y mi conocimiento previo: título, descripción, presupuesto mínimo y máximo, moneda, tipo fijo u hora, habilidades, país del cliente, fecha de envío [NV]                                                                                                                             |
| Cómo se postula      | Un "bid" en la plataforma con monto, plazo y texto. Los bids consumen cupos pagos [NV]                                                                                                                                                                                                            |
| Acción soportada     | `draft_proposal` (monto, plazo, texto) para pegar a mano. `form_prefill` no aplica: sería automatizar la web, prohibido por 33                                                                                                                                                                    |
| Pago estructurado    | Sí (presupuesto y tipo), si hubiera acceso permitido [NV]                                                                                                                                                                                                                                         |
| Librerías            | `freelancersdk` 0.1.20, LGPLv3, última publicación 2019-02-07: sin mantenimiento [V]                                                                                                                                                                                                              |
| Proyectos existentes | La búsqueda en GitHub devolvió 0 repos [V]                                                                                                                                                                                                                                                        |
| Riesgos              | Cierre de cuenta por violar los términos. Costo de bids. Los datos del cliente son personales                                                                                                                                                                                                     |

### 4. Workana

| Tema                 | Hallazgo                                                                                                                                                                                                                                                        |
|----------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Acceso técnico       | No encontré API pública. `robots.txt` bloquea `/api/`, `/login`, `/dashboard`, `/inbox`, `/messages/`, `/threads/` [V]. El listado `/jobs` no está bloqueado en `robots.txt` [V]                                                                                |
| Anti-bot             | Una petición simple a `/jobs?...` devolvió HTTP 403 con página de Cloudflare (5145 bytes) [V]. Eludirlo exigiría navegador con huella o proxys: no lo hago                                                                                                      |
| Términos de uso      | Prohíben "utilizar un robot, araña web, procesos manuales y/o automáticos o dispositivos para realizar minería de datos, rastreos, extraer información o indexar el Sitio de Workana" [V]. Aunque `/jobs` figure permitido en `robots.txt`, los términos mandan |
| Estructura del dato  | Proyectos con título, descripción, rango de presupuesto con moneda, habilidades, país del cliente, cantidad de propuestas [NV]                                                                                                                                  |
| Cómo se postula      | Propuesta dentro de la plataforma, con sesión iniciada [NV]                                                                                                                                                                                                     |
| Acción soportada     | `draft_proposal` solo en modo manual                                                                                                                                                                                                                            |
| Pago estructurado    | Sí (rango y moneda) [NV]                                                                                                                                                                                                                                        |
| Librerías            | Ninguna aplicable                                                                                                                                                                                                                                               |
| Proyectos existentes | 5 scrapers en GitHub, todos con 0 o 1 estrella; 3 sin licencia, 2 con MIT, uno de ellos solo un enlace a un servicio de Apify [V]. No son reutilizables ni respetan los términos                                                                                |
| Riesgos              | Baneo de cuenta, bloqueo por Cloudflare, datos personales de clientes                                                                                                                                                                                           |

**Alcance reducido propuesto para Workana ("modo pegar")**: el usuario abre el proyecto en su propio navegador y pega el enlace y el texto en el comando. El módulo sanea el texto con `posting_guard`, guarda el job con `db.upsert_job` (portal `workana`), calcula la tarifa implícita y genera el borrador de propuesta. El módulo no hace ninguna petición a `workana.com`. Una variante a evaluar: leer los emails de alertas de proyectos que el propio usuario recibe, con `tools/gmail_inbox.py` (IMAP de solo lectura). No verifiqué que Workana envíe esas alertas [NV].

El mismo modo "pegar" sirve para Freelancer.com si no se consigue permiso.

## Librerías

| Librería        | Licencia       | Mantenimiento              | Ya instalada | Encaje con `requirements.txt`                                                                       |
|-----------------|----------------|----------------------------|:------------:|-----------------------------------------------------------------------------------------------------|
| `praw` 8.0.3    | BSD            | Publicada 2026-08-12 [V]   |      No      | Agrega dependencia y hace sus propias peticiones: salta `tools.net`. Descartada salvo decisión tuya |
| `asyncpraw`     | BSD            | 8.0.3 [V]                  |      No      | Igual que `praw`, y es asíncrona: no encaja con el estilo síncrono del repo                         |
| `freelancersdk` | LGPLv3         | Última versión en 2019 [V] |      No      | Sin mantenimiento y no la usaría aunque hubiera permiso                                             |
| `playwright`    | Apache-2.0     | 1.66.1 [V]                 |      Sí      | Solo `browser_apply` la usa, y solo en hosts aprobados. No se usa para estas fuentes                |
| `feedparser`    | BSD-2-Clause   | 6.0.14 [V]                 |      No      | Innecesaria: no usamos RSS en estas fuentes                                                         |
| `requests`      | (ya instalada) | n/a                        |      Sí      | Vía `tools.net.get_with_retry`. Alcanza para HN y para Reddit si se resuelve el POST del token      |

Conclusión: **no hace falta ninguna dependencia nueva** para HN. Para Reddit hay que decidir cómo se obtiene el token (ver decisión 4).

## Mapa fuente → acción y pago

| Fuente         | Acción                         | Pago declarado en forma estructurada | Consecuencia para el filtro por tarifa                           |
|----------------|--------------------------------|:------------------------------------:|------------------------------------------------------------------|
| HN             | `draft_message`                |                  No                  | Casi siempre "pago desconocido". No se descarta ni se inventa    |
| Reddit         | `draft_message`                |                  No                  | Igual. Se puede extraer una cifra del texto solo si es explícita |
| Freelancer.com | `draft_proposal` (modo manual) |               Sí [NV]                | Tarifa implícita calculable si hay horas estimadas               |
| Workana        | `draft_proposal` (modo manual) |               Sí [NV]                | Igual                                                            |

`form_prefill` no aplica a ninguna de las cuatro: las propuestas viven detrás de un login, no son formularios en hosts aprobados por `browser_apply`, y automatizarlas violaría los términos de Freelancer.com y Workana.

## Decisiones pendientes

1. **Freelancer.com.** Opciones: (a) pedir permiso escrito a Freelancer y, mientras tanto, solo modo "pegar"; (b) solo modo "pegar" definitivamente; (c) sacarla del alcance. Recomiendo (b) con (a) en paralelo si te interesa.
2. **Workana.** Confirmo el alcance reducido: solo modo "pegar" y, si lo querés, lectura de tus emails de alertas. No hay descubrimiento automático.
3. **HN.** Como el hilo "Freelancer?" no existe más, propongo cambiar el objetivo a filtrar contratos y freelance dentro de "Who is hiring?", reusando `ingest_boards`. Alternativa: mantener el adaptador para el archivo histórico, que no sirve para postular.
4. **Reddit.** Para respetar la regla de red hay dos caminos: (a) autorizar una excepción documentada para el POST del token OAuth y usar `get_with_retry` para el resto de los GET; (b) agregar `praw` y aceptar que sus peticiones salten el gateway. Recomiendo (a). También necesito saber si tenés (o querés crear) credenciales de desarrollador de Reddit.
5. **Orden de adaptadores.** Con estos datos propongo: HN (filtro de contratos en "Who is hiring?") → Reddit → modo "pegar" genérico para Workana y Freelancer.com. Esto reemplaza la hipótesis inicial.

## Actualización tras las decisiones

### Reddit: sin acceso nuevo para uso personal

Pregunta: ¿Reddit aprueba apps nuevas de uso personal? Respuesta: no hay una vía abierta, así que Reddit queda fuera del alcance.

- La Responsible Builder Policy oficial exige solicitar acceso y obtener aprobación explícita antes de usar cualquier dato de Reddit por API [V, fragmento de búsqueda del artículo oficial; la página devolvió 403 a mi lector].
- Varias fuentes secundarias coinciden en que Reddit dejó de recibir solicitudes nuevas el 2026-10-31, empieza a retirar apps no registradas el 2027-01-12 y cierra el acceso público restante en marzo de 2027 [NV: no hay confirmación en una página oficial que pude abrir].
- No tenés credenciales de desarrollador. Sin ellas el acceso por API es imposible, y el `robots.txt` de Reddit (`Disallow: /`) impide leer la web.

Consecuencia: no se extiende `tools.net` con `data=` y `auth=`, y no se instala `praw`.

## Fase 1b: tableros remotos adicionales con feed o API pública

Criterio pedido: solo los que permitan explícitamente el acceso. Revisé 12 dominios fuera de `config/portals.yaml` (robots.txt, feed y términos) el 2026-12-31.

| Tablero                 | Resultado                                                                                                                                                | Veredicto                                       |
|-------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------|-------------------------------------------------|
| Real Work From Anywhere | `robots.txt`: `Allow: /`, solo `/go/` bloqueado [V]. Publica un feed `/rss.xml` con enlace "RSS" en el pie [V]. No encontré página de términos (404) [V] | Candidato, con reservas: no hay permiso escrito |
| JustJoin.it             | `robots.txt` bloquea `/api/` [V]                                                                                                                         | Descartado                                      |
| PowerToFly              | `robots.txt` bloquea `/api/*` [V]                                                                                                                        | Descartado                                      |
| The Muse                | Cloudflare devuelve 403 a la API pública, y la documentación no se pudo leer [V]                                                                         | Descartado: no se puede verificar permiso       |
| EU Remote Jobs          | La ruta REST responde 401 y el feed devuelve HTML [V]                                                                                                    | Descartado                                      |
| DailyRemote             | Sin feed RSS (404) [V]                                                                                                                                   | Descartado                                      |
| Remote Python           | Sin `robots.txt` ni feed (404) [V]                                                                                                                       | Descartado                                      |
| NoDesk, Lever Jobs      | `robots.txt` con señales de contenido sobre uso con IA que no analicé a fondo [NV]                                                                       | Descartado por falta de verificación            |
| remote.co               | No respondió (HTTP 000) [V]                                                                                                                              | Descartado                                      |
| WeWorkRemotely          | Ya está en `config/portals.yaml`                                                                                                                         | Sin cambios                                     |

Propuesta: solo **Real Work From Anywhere** (`https://www.realworkfromanywhere.com/rss.xml`), como una entrada más de `rss_feeds` en `config/local/portals.yaml`, sin código nuevo. Dos advertencias: el XML del feed no es válido para un parser estricto (error en la línea 100), así que hay que comprobar si `ingest_boards.fetch_rss` lo tolera; y ningún texto del sitio autoriza de forma explícita el uso automatizado, así que es tu decisión si "publica un feed RSS y su `robots.txt` lo permite" alcanza para tu criterio.

## Fuentes consultadas

- [Freelancer SDK en GitHub][fl-sdk]
- [Freelancer.com User Agreement][fl-terms]
- [Freelancer.com robots.txt][fl-robots]
- [HN API oficial][hn-api]
- [HN robots.txt][hn-robots]
- [Reddit Data API Terms][reddit-terms]
- [Reddit robots.txt][reddit-robots]
- [Workana robots.txt][wk-robots]
- [Workana Términos y Condiciones][wk-terms]
- Peticiones directas a `hn.algolia.com/api/v1`, PyPI JSON y la API de búsqueda de GitHub, hechas el 2026-12-31.

<!-- Links -->
[fl-robots]: https://www.freelancer.com/robots.txt
[fl-sdk]: https://github.com/freelancer/freelancer-sdk-python
[fl-terms]: https://www.freelancer.com/about/terms
[hn-api]: https://github.com/HackerNews/API
[hn-robots]: https://news.ycombinator.com/robots.txt
[reddit-robots]: https://www.reddit.com/robots.txt
[reddit-terms]: https://redditinc.com/policies/data-api-terms
[wk-robots]: https://www.workana.com/robots.txt
[wk-terms]: https://help.workana.com/hc/es/articles/360041499974-T%C3%89RMINOS-Y-CONDICIONES-DE-WORKANA
