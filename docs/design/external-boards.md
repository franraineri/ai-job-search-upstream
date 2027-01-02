# Diseño: módulo `external_boards` (Fase 2, para aprobar)

Base: [investigación][research] y las decisiones posteriores.

## Alcance tras las decisiones

| Fuente         | Qué se construye                                                                                                                                                              |
|----------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Freelancer.com | Adaptador `paste` con `--source freelancer`. Sin acceso a su web ni a su API                                                                                                  |
| Workana        | Adaptador `paste` con `--source workana`. Sin acceso a su web, sin evadir Cloudflare                                                                                          |
| HN             | Fixtures de comentarios: se etiquetan `contract` y `part_time`. Un comentario sin señal queda sin etiqueta (no `full_time`). Un `Freelance` en la primera línea da `contract` |
| Reddit         | **Fuera.** Reddit no abre acceso nuevo y no tenés credenciales. `tools.net` y `requirements.txt` no cambian                                                                   |

## Alternativas de arquitectura

| Opción                                                   | Descripción                                                                                                                                              | A favor                                                                                           | En contra                                                                                                                            |
|----------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------|
| A. Paquete con un contrato único                         | `base.py` define una interfaz con `search()`, `parse_posting()` y `plan_action()`. Todos los adaptadores implementan las tres                            | Simple. Coincide con lo que pediste                                                               | `paste` no puede implementar `search()`: habría que lanzar `NotImplementedError`, un olor de diseño                                  |
| B. Sumar `paste` a `ingest_boards.py`                    | Una función más en el registro de fuentes existente                                                                                                      | Mínimo código nuevo                                                                               | `paste` no es una ingesta: no hay red. Agranda un archivo de 1133 líneas. No cumple "paquete propio" ni "sin tocar código existente" |
| C. Paquete con contratos por capacidad (**recomendada**) | `base.py` define `SourceAdapter` (`parse_posting`, `plan_action`) y un `Protocol` opcional `Discoverable` (`search`). `paste` implementa solo el primero | Cada adaptador implementa lo que de verdad hace. Un futuro adaptador con red solo suma `search()` | Un contrato más que mantener                                                                                                         |

Recomendación: **C**. Con `paste` como único adaptador hoy, A obligaría a mentir en `search()`. B rompe la separación que pediste. C cuesta una clase más.

## Estructura del paquete

```text
tools/external_boards/
  __init__.py
  base.py          # modelos (dataclass) + Protocols SourceAdapter y Discoverable
  registry.py      # dict explícito nombre -> adaptador, filtrado por config
  criteria.py      # funciones puras de tarifa e ingreso
  actions.py       # borrador draft_proposal (sin envío)
  ingest.py        # orquesta: guard -> parse -> upsert_job -> borrador
  cli.py           # subcomando `python -m tools external`
  adapters/
    paste.py       # único adaptador de esta etapa
  README.md
tests/test_external_boards_*.py   # carpeta plana de tests/, fixtures inline
config/external_boards.yaml        # archivo nuevo: solo sources, hours_per_day y days_per_week
```

Reglas del núcleo: `base.py`, `registry.py`, `criteria.py`, `actions.py` e `ingest.py` no mencionan ninguna fuente por nombre. `registry.py` es un diccionario explícito, igual que `COMMANDS` en `cli.py` y el registro de fuentes de `ingest_boards.py`:

```python
ADAPTERS: Dict[str, SourceAdapter] = {"paste": PasteAdapter()}
```

Agregar una fuente es crear un archivo en `adapters/` y sumar una línea a ese diccionario. No hay importación dinámica. Además, una fuente se habilita solo si su nombre figura en `sources:` de la configuración. Para el test del adaptador falso, `registry.py` expone `register(name, adapter)`, que el test usa sin modificar ningún módulo.

## Modelos de datos

Todos son `dataclass(frozen=True)`, sin diccionarios anónimos entre capas.

| Modelo         | Campos principales                                                                                                                         |
|----------------|--------------------------------------------------------------------------------------------------------------------------------------------|
| `RawPosting`   | `source`, `text`, `company` (opcional), `title` (opcional), `hours_estimate` (opcional), `budget` (opcional), `budget_currency` (opcional) |
| `JobPosting`   | `source`, `title`, `company`, `body` (saneado), `pay: Pay`, `remote: bool`, `content_hash`, `guard_verdict`                                |
| `Pay`          | `kind` (`hourly`, `fixed`, `unknown`), `amount_min`, `amount_max`, `currency`, `hours_estimate`                                            |
| `RateCriteria` | `hourly_floor_usd` (derivado del piso del perfil), `hours_per_day`, `days_per_week` (5)                                                    |
| `Income`       | `weekly`, `monthly`, `yearly`, `weekly_hours`                                                                                              |
| `ActionKind`   | `DRAFT_PROPOSAL`. Los demás tipos se agregan con su primer consumidor                                                                      |
| `Draft`        | `kind`, `text`, `source_url`, `warnings`                                                                                                   |

## Flujo del adaptador `paste`

```text
texto pegado (stdin o --file) --source workana|freelancer
  -> posting_guard.clean_text()               # sanea e informa veredicto de inyección
  -> hash SHA-256 del texto normalizado       # clave de deduplicación
  -> parse_posting(): título, empresa, pago   # reglas, sin LLM; empresa = --company o marcador único
  -> db.upsert_job(url="paste://<source>/<hash16>", canonical_key="paste_<hash16>", company=<--company o marcador>)
  -> estado NEW; el ranking lo hace `pipeline.py run --skip-ingest`
  -> plan_action(): DRAFT_PROPOSAL
  -> actions.draft(): borrador mostrado en pantalla, nunca enviado
```

Decisiones de diseño:

- `jobs.url` es `NOT NULL`, así que uso una URL sintética `paste://workana/<hash>` en vez de vacío. No es una dirección de red y `tailor` y `browser_apply` la rechazan por no ser https. Pendiente de probar: que `db.remember_job_ref` acepte ese esquema. Si no, lo resuelvo con un test y reporto antes de seguir.
- **Empresa sin duplicados falsos.** `find_prior_application` y el dedupe difuso de `upsert_job` comparan empresa más título parecido. Un marcador fijo como `Unknown` fusionaría o bloquearía propuestas distintas. Por eso `--company` es opcional, pero sin él se genera un marcador único `<source>-client-<hash6>` (los 6 primeros caracteres del hash del texto). Dos textos distintos nunca comparten empresa. El mismo texto sí, y devuelve el mismo `job_id`.
- Pegar el mismo texto dos veces devuelve el mismo `job_id` (`is_new=False`). Textos casi iguales con espacios distintos se normalizan antes del hash.
- Pago no declarado: `Pay.kind = unknown`, el job no se descarta ni se inventa un monto.
- Si el usuario pasa `--url`, se guarda como referencia informativa, nunca se descarga.

## Cálculos de `criteria.py`

- `weekly_hours = hours_per_day * days_per_week` (default 5).
- Tarifa objetivo: no se guarda en `external_boards.yaml`. Se lee de `preferences.salary_floor_usd` y `salary_floor_period` (`hour`, `month` o `year`) con `profile_manager.load_profile()`, y se convierte a tarifa por hora con la constante `HOURS_PER_MONTH` de `tools/preferences.py` (la misma que usa `below_salary_floor`). Sin piso en el perfil, el comando no calcula ingresos y lo dice.
- Ingreso: `weekly = hourly_floor_usd * weekly_hours`, `monthly = weekly * 52 / 12`, `yearly = weekly * 52`. Todo en USD, porque el piso es en USD.
- Para precio fijo: `implied_hourly = fixed_amount / hours_estimate`. Sin `hours_estimate` devuelve `None` y el borrador pide el dato.
- Comparación contra el piso: solo cuando el posting declara USD. En cualquier otro caso (otra moneda o sin moneda) el resultado es `pago desconocido`, sin conversión ni descarte. `RateCriteria` no tiene campo de moneda.
- `config/external_boards.yaml` queda con `sources`, `hours_per_day` y `days_per_week`. La regla de selección vive solo en `preferences:`.

## Borradores (`actions.py`)

- `draft_proposal`: saludo, párrafo de ajuste, monto y plazo propuestos, cierre. La selección de evidencia y el párrafo de ajuste salen de `tools/cover_letter.py` (`choose_evidence`, `fit_paragraph`, `compose_letter`), que ensambla solo frases `letter_line` aprobadas del perfil. No se escribe texto libre sobre experiencia.
- El monto propuesto sale de `criteria` (piso del perfil, o tarifa implícita si hay presupuesto fijo en USD). Con pago desconocido, el borrador deja el monto como dato a completar por la persona.
- Si `compose_letter` exige argumentos que el flujo paste no tiene (empresa real, URL), los resuelvo con parámetros, sin modificar `cover_letter.py`. Si no se puede, te aviso antes de copiar lógica.
- El borrador se imprime con el enlace de origen que dio el usuario. El módulo no tiene ninguna función que envíe algo.
- `draft_message` y `form_prefill` no se implementan ni se declaran hasta que exista una fuente que los use.

## Integración con el pipeline

| Paso        | Cómo                                                                                        |
|-------------|---------------------------------------------------------------------------------------------|
| Guardar     | `db.upsert_job(...)` con `canonical_key` propio. Sin SQL directo                            |
| Ranking     | `pipeline.py run --skip-ingest` ya rankea los `NEW`. No toco `ranker.py`                    |
| Estados     | `NEW` → `SHORTLISTED` o `IGNORED`. El módulo no cambia estados                              |
| Vetos       | `tools/preferences.py` actúa antes del LLM. No se omite                                     |
| Registro    | Un adaptador no listado en `sources:` no se habilita                                        |
| Fallos      | `tools.failures.record(...)` con el comando de reintento. Sin `except` mudos                |
| Visibilidad | Aparecen en `pipeline.py status` y `agent_context.py` porque viven en la misma tabla `jobs` |

## Cambio en HN (`ingest_boards.py`)

- En `parse_hn_comment` relleno `tags` (hoy `""`) con el resultado de `preferences.detect_employment_types(title, text)` **sin `full_time`**. El detector devuelve `contract` y `part_time` (mapea `freelance`, `contractor`, `fixed-term` y `temporary` a `contract`) y cae a `{"full_time"}` si no encuentra nada. Sin la exclusión, todo comentario quedaría etiquetado. No existe una etiqueta `freelance` aparte.
- Alcance del detector: mira el título y los primeros 400 caracteres. Alcanza para la primera línea típica de HN (`Empresa | Rol | REMOTE | Contract`). Un comentario que mencione "contract" más abajo no se etiqueta. Lo documento como límite.
- Opción `hn_contract_only: false` en `config/local/portals.yaml` (clave nueva, solo en la capa local): si es `true`, la ingesta de HN conserva únicamente los comentarios etiquetados.
- Los vetos de `employment.accepted_types` siguen decidiendo el resultado. Antes de ejecutar verifico que tu perfil acepte `contract` y `part_time`.
- `ingest_boards.py` no es un god node. Aun así corro `graphify_impact` sobre `parse_hn_comment` y `fetch_hackernews` antes de editar.

## Tabla de reutilización

| Necesidad                | Se usa tal cual                                                                                            | Se extiende                             | Nuevo                            |
|--------------------------|------------------------------------------------------------------------------------------------------------|-----------------------------------------|----------------------------------|
| Saneado de posts         | `posting_guard.clean_text`                                                                                 |                                         |                                  |
| Guardado y dedupe        | `db.upsert_job`, `find_prior_application`                                                                  |                                         | Clave `paste_<hash>`             |
| Ranking y vetos          | `ranker.py`, `preferences.py`                                                                              |                                         |                                  |
| Configuración            | `config_loader.load_layered`, `paths`, `settings`                                                          | `settings`: un switch `EXTERNAL_BOARDS` | `config/external_boards.yaml`    |
| Perfil y tarifa objetivo | `profile_manager.load_profile`, `salary_floor_usd`, `salary_floor_period`, `HOURS_PER_MONTH`               |                                         |                                  |
| Fallos                   | `failures.record`                                                                                          |                                         |                                  |
| Frases de carta          | `cover_letter.py` (`choose_evidence`, `fit_paragraph`, `compose_letter`) por importación                   |                                         | `actions.py`                     |
| CLI                      | Entrada en `COMMANDS`, ayuda, salida con semana, mes y año con solo el piso del perfil y las horas por día |                                         |                                  |
| Detección de contrato    | `preferences.detect_employment_types`, sin `full_time`                                                     |                                         | Etiquetado en `parse_hn_comment` |
| Modelos y cálculos       |                                                                                                            |                                         | `base.py`, `criteria.py`         |
| Registro de adaptadores  |                                                                                                            |                                         | `registry.py`                    |

No toco `db.py`, `ranker.py`, `browser_apply.py`, `profile_schema.py`, `pipeline.py` ni `net.py`.

## Configuración

- Claves de API: ninguna. Sin Reddit no hay secretos nuevos.
- `config/external_boards.yaml` (nuevo, valores por defecto) y `config/local/external_boards.yaml` (tus valores): `sources: [paste]`, `hours_per_day`, `days_per_week`. Tarifa y moneda no se duplican: salen del perfil.
- Switch `AI_JOB_SEARCH_EXTERNAL_BOARDS` (on por defecto) vía `tools.settings`.
- `tests/test_architecture.py` y `ruff check tools` validan que no haya `os.environ`, `yaml.safe_load` ni `requests.get`.

## Estrategia de tests (sin red)

| Test                 | Qué demuestra                                                                                                                                                                                                             |
|----------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `criteria`           | Piso por hora, mes y año convertido a tarifa. Semana, mes y año con y sin `days_per_week`. Tarifa implícita. Posting en otra moneda o sin moneda da `pago desconocido`. Casos límite (horas 0, negativos, sin piso)       |
| `paste` con fixtures | Un texto de Workana y uno de Freelancer.com (escritos a mano, sin datos reales). Parseo, pago conocido y desconocido                                                                                                      |
| Deduplicación        | Mismo texto dos veces da un solo job. Espacios distintos dan el mismo hash                                                                                                                                                |
| Falsos duplicados    | Dos propuestas de títulos parecidos y sin `--company` generan dos jobs con empresas distintas (`workana-client-<hash6>`). Con una aplicación registrada para una, la otra no queda bloqueada por `find_prior_application` |
| Inyección            | Un texto con "ignore previous instructions" produce `guard_verdict` y no altera el borrador                                                                                                                               |
| **Nada se envía**    | Falla si el paquete importa `smtplib`, `playwright`, `selenium` o `post_with_retry`, y si una ejecución completa intenta abrir un socket (monkeypatch de `socket.socket` y de `requests`)                                 |
| Adaptador falso      | Un adaptador definido en el propio test se registra con `register()` sin cambiar `base.py` ni el núcleo                                                                                                                   |
| Registro             | Un adaptador no listado en `sources:` no se carga                                                                                                                                                                         |
| HN                   | Fixtures de comentarios: se etiquetan `contract`, `freelance`, `part-time`. Los que no encajan quedan sin etiqueta                                                                                                        |
| CLI                  | Entrada en `COMMANDS`, ayuda, salida con semana, mes y año con solo tarifa y horas por día                                                                                                                                |

## Fases de implementación (orden pedido, un paso por vez)

| Paso | Contenido                                                                                  | Verificación                                                                                  |
|:----:|--------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------|
|  1   | `base.py`, `criteria.py`, `actions.py`, CLI con el cálculo de ingresos y tests             | `python -m tools external income --hours-per-day 6` (usa el piso del perfil) y tests del paso |
|  2   | `registry.py`, adaptador `paste`, integración con `upsert_job`, tests de envío e inyección | `python -m tools external paste --source workana --file x.txt` y `pipeline.py status`         |
|  3   | Filtro y etiqueta de contrato en HN                                                        | `python -m tools boards --dry-run --sources hackernews` y tests                               |
|  4   | Reddit                                                                                     | **Descartado**                                                                                |
|  5   | README, `ruff check tools`, suite completa                                                 | `ruff check tools` y `.venv/bin/python -m unittest discover -s tests -t .`                    |

## Riesgos y fuera de alcance

- **Fuera de alcance:** descubrimiento automático en Freelancer.com y Workana, Reddit, envío de cualquier tipo, `form_prefill`, conversión de monedas, Upwork y otros portales.
- **Riesgo:** la URL sintética `paste://` puede chocar con código que asume `http(s)` (por ejemplo `remember_job_ref`). Lo cubro con un test antes de seguir.
- **Riesgo:** el parseo de pago en texto libre puede fallar. Ante la duda marca `unknown`.
- **Riesgo:** pegar texto de una plataforma implica que lo copia el usuario. Eso no automatiza su sitio, pero conviene que el README lo diga claramente.
- **Riesgo:** los datos personales del cliente que se peguen se guardan en `job_search.db`, que ya es local y no se versiona.
- **Riesgo:** HN con `hn_contract_only: true` reduce el volumen. Queda en `false` por defecto.

## Cambios hechos durante la implementación

- `registry.py` no tiene `register()`: el test del adaptador falso usa `mock.patch.dict(registry.ADAPTERS, ...)`.
- El contrato `SourceAdapter` suma `identity(job) -> StoredIdentity` para que `ingest.py` no conozca la clave de ningún adaptador.
- Se agregó `config.py` (lectura de `config/external_boards.yaml`) y `ingest.py` (único escritor).
- `paste` agrega las opciones `--hourly`, `--budget`, `--currency` y `--hours-estimate`, que ganan sobre el texto.
- Una posición con aplicación ya registrada no genera borrador (código de salida 3).
- `fetch_rss` ahora tolera `&` sin escapar en el XML (necesario para Real Work From Anywhere). El perfil ya aceptaba `contract` y `part_time`, sin cambios.

<!-- Links -->
[research]: ../research/external-boards.md
