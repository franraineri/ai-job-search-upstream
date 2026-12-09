# Guía de uso y configuración

Esta guía explica cómo dejar el repositorio funcionando con tus datos y para el tipo de búsqueda que quieras: cualquier rol de IT (backend, frontend, QA, DevOps, datos, móvil, seguridad, ML u otro) y cualquier plan (remoto o presencial, junior o senior, contrato o planta, con o sin presupuesto para un modelo).

El sistema trae ofertas de empleo, las puntúa contra tu perfil, genera un CV y una carta para cada una y pre-llena el formulario. **Nunca envía nada por su cuenta salvo que lo habilites de forma explícita**: por defecto se detiene antes del botón Submit y lo presionás vos.

## 1. Requisitos

| Requisito                         | Para qué                                                                         | Obligatorio                 |
|-----------------------------------|----------------------------------------------------------------------------------|-----------------------------|
| Python 3.10 o superior            | Todas las herramientas de `tools/`                                               | Sí                          |
| Typst                             | Compilar el CV y la carta en PDF (`tailor.py`)                                   | Para preparar postulaciones |
| Google Chrome                     | Pre-llenar formularios (`browser_apply.py`, Playwright)                          | Para postular               |
| Una clave de API o Ollama         | Puntuar ofertas con un modelo. Sin esto rankea una heurística por palabras clave | No                          |
| Contraseña de aplicación de Gmail | Detectar respuestas de empleadores (`gmail_inbox.py`, solo lectura)              | No                          |

## 2. Instalación (una vez)

```bash
git clone <url-de-tu-repo> ai-job-search && cd ai-job-search
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chrome
cp .env.example .env
```

Instalá Typst desde su sitio oficial (macOS: `brew install typst`). En Windows usá `python` donde esta guía dice `python3`. El archivo `.env` está ignorado por git: ahí van tus claves, nunca en archivos versionados.

## 3. Configuración en cinco pasos

### Paso 1. Tu perfil

El perfil es la única fuente de verdad: el CV, la carta y las respuestas de los formularios usan solo hechos que estén ahí. Un clon nuevo no trae perfil: la primera corrida crea uno de ejemplo ("Your Name") para que nada se rompa, y el sistema se niega a postular con él. Elegí una forma de reemplazarlo:

```bash
cp profile/master_profile.example.yaml profile/master_profile.yaml   # y editarlo a mano
python3 tools/import_github.py TU_USUARIO                             # suma tus repos públicos
python3 tools/import_linkedin.py linkedin-export.zip                  # fusiona tu export de LinkedIn
python3 tools/profile_manager.py --ingest-pdf mi-cv.pdf               # enriquece desde tu CV en PDF
python3 tools/profile_manager.py --audit                              # revisa consistencia y afirmaciones sin respaldo
```

El comando `/setup` de Claude Code te entrevista, pero alimenta el flujo conversacional (`/apply`, `/rank`). El pipeline automático lee `profile/master_profile.yaml`, así que completá ese archivo con alguna de las opciones de arriba. Escribí solo lo que puedas defender en una entrevista: lo que tu experiencia o tus proyectos no respalden, el sistema lo omite.

### Paso 2. Tu rol (preset)

Un preset define los términos de búsqueda, las palabras clave de tu especialidad, las empresas objetivo y las reglas de puntuación. Hay uno por especialidad:

| Preset             | Para quién                           | Se enfoca en                                 |
|--------------------|--------------------------------------|----------------------------------------------|
| `backend`          | Backend, APIs, sistemas distribuidos | REST, gRPC, SQL, Kafka, microservicios       |
| `frontend`         | Interfaces web                       | React, Angular, Vue, TypeScript              |
| `fullstack`        | Producto de punta a punta            | Node, React, Python, SQL                     |
| `qa-testing`       | QA, SDET, automatización de pruebas  | Selenium, Playwright, Cypress, pytest        |
| `devops-sre`       | DevOps, SRE, plataforma, cloud       | Kubernetes, Terraform, CI/CD, observabilidad |
| `data-engineering` | Datos y analytics                    | Spark, Airflow, dbt, warehouses              |
| `mobile`           | iOS, Android, multiplataforma        | Swift, Kotlin, Flutter, React Native         |
| `security`         | Seguridad de aplicaciones y cloud    | OWASP, pentest, DevSecOps                    |
| `ml-ai`            | ML, IA aplicada, MLOps               | PyTorch, LLM, MLOps                          |
| `generic-it`       | Cualquier rol de software            | Base amplia si ningún preset encaja          |
| `quantum`          | Software cuántico                    | Qiskit, PennyLane, compiladores              |

```bash
python3 tools/presets.py list
python3 tools/presets.py show qa-testing
python3 tools/presets.py apply qa-testing --dry-run     # ver qué cambiaría, sin escribir
python3 tools/presets.py apply qa-testing               # aplicar
python3 tools/presets.py apply backend devops-sre       # varios roles a la vez
```

`apply` hace tres cosas, y ninguna toca archivos versionados:

- Escribe `config/local/portals.yaml` con tus términos de búsqueda y filtros.
- Escribe `config/local/companies.yaml` con las empresas de los tableros ATS públicos que no son del rubro cuántico.
- Actualiza `target_roles`, `scoring` y `rules` en tu perfil, después de guardar una copia en `backups/`.

Para volver a los valores por defecto de búsqueda y empresas, borrá los archivos de `config/local/`. Los cambios en tu perfil quedan; la copia previa está en `backups/`. Para crear tu propio preset, copiá uno de `config/presets/`, cambiá el `id` (debe coincidir con el nombre del archivo) y ajustá las listas.

#### Un rol que no está en la lista

Creá tu propio preset. Queda en `config/local/presets/` (ignorado por git) y se usa igual que los demás:

```bash
python3 tools/presets.py new ux-designer --roles "UX Designer,Product Designer" --rule non_engineering=off
python3 tools/presets.py new qa-testing-es --from qa-testing --extend --terms "Analista QA,Tester de software"
python3 tools/presets.py validate ux-designer          # errores y avisos de calidad
python3 tools/presets.py apply ux-designer --dry-run
```

Sin más datos, `new` deriva las listas solo de los nombres del rol: es un punto de partida, no un resultado. Completá el archivo con los títulos reales del puesto, sinónimos y herramientas. Dos cosas importan mucho:

- `require_keywords` y `title_keywords` comparan por subcadena sin límites de palabra: `api` coincide con `rapid` y `ui` con `build`. Usá frases o palabras de 4 letras o más. `validate` te avisa.
- Para roles que no son de ingeniería, apagá `non_engineering` y, si querés puestos de gestión, `management` (`--rule non_engineering=off --rule management=off`). Si escribís el YAML a mano, poné `mode: 'off'` entre comillas.

Para pedirle a un agente que lo haga por vos, usá el skill descrito en la sección 6.

Lo que un preset no ajusta, lo ajustás vos en `config/local/portals.yaml`. Los valores del repo vienen pensados para su autor, así que revisá dos cosas:

```yaml
jobspy:
  regions:                  # países donde buscar; cada término corre en cada región
    - { name: "Brazil", location: "Brazil", country_indeed: "brazil" }
    - { name: "Worldwide remote", location: "Remote", country_indeed: "usa" }
job_boards:
  himalayas_country: "Brazil"   # solo ofertas abiertas a quien vive ahí; "" para todas
```

Agregar empresas propias. Primero averiguá en qué ATS publica cada una (el comando no escribe nada):

```bash
python3 tools/ats_prober.py "Nombre de la empresa" "Otra empresa"
```

Después sumalas a `config/local/companies.yaml`. La clave `+companies` agrega a la lista en vez de reemplazarla:

```yaml
+companies:
  - name: "Mi empresa objetivo"
    ats_provider: "greenhouse"    # greenhouse | lever | ashby | workable | recruitee | personio
    slug: "miempresa"
    domain: "miempresa.com"
```

### Paso 3. El motor de puntuación

| Opción                        | Costo   | Cómo se activa                                                                 | Cuándo conviene                                      |
|-------------------------------|---------|--------------------------------------------------------------------------------|------------------------------------------------------|
| Heurística por palabras clave | Gratis  | No configurar nada                                                             | Probar el flujo o filtrar un volumen grande          |
| Modelo local con Ollama       | Gratis  | `tools/local_llm.sh` (aislado con sandbox, solo macOS)                         | Privacidad y costo cero; los puntajes son más toscos |
| API compatible con OpenAI     | Por uso | `OPENAI_API_KEY` en `.env`; opcional `OPENAI_BASE_URL` y `AI_JOB_SEARCH_MODEL` | Mejor calidad de ranking y de respuestas             |

Controlá el gasto antes de correr: `pipeline.py run --dry-run` estima el costo, y `--max-cost 1.50` o `--max-llm-calls 40` ponen un tope. Con un modelo local pequeño, tomá el shortlist como una segunda opinión y revisalo a mano antes de preparar documentos.

### Paso 4. Las reglas de tu plan

Todas las decisiones de filtrado viven en el bloque `preferences:` de `profile/master_profile.yaml`. La referencia completa de cada clave está en [config/PREFERENCES.md][prefs]. Recetas habituales:

| Si tu plan es...                                 | Tocá esto en `preferences:`                                                                        |
|--------------------------------------------------|----------------------------------------------------------------------------------------------------|
| Solo remoto                                      | `remote_only: true`                                                                                |
| Aceptar también presencial o híbrido             | `remote_only: false`; `relocation: true` si te mudarías                                            |
| Primer empleo, junior o pasantías                | `employment.penalties.internship: 0`, `seniority.senior_penalty: 3.0`, `shortlist_threshold: 6.5`  |
| Senior, lead o gestión                           | `seniority.senior_penalty: 0`, `rules.management: {mode: "off"}`                                   |
| Contrato, freelance o medio tiempo               | `employment.accepted_types: [contract, part_time]`                                                 |
| Un sueldo mínimo                                 | `salary_floor_usd: 3000` y `salary_floor_period: month` (o `hour`, `year`)                         |
| Trabajar desde un país con restricciones de visa | Bloque `work_authorization` (ciudadanías, país actual, regiones autorizadas)                       |
| Varias especialidades a la vez                   | `presets.py apply backend qa-testing` y, si hace falta, `scoring.tracks`                           |
| Ver más ofertas o menos ruido                    | Bajar o subir `shortlist_threshold`; en `config/local/portals.yaml`: `results_wanted`, `hours_old` |

Cada regla (`rules.*`) acepta `veto` (descarta), `penalty` (resta puntos) u `off` (la ignora). Después de cambiar reglas, volvé a puntuar lo ya guardado con `python3 tools/pipeline.py run --skip-ingest --refresh-stale`.

### Paso 5. Primera corrida

```bash
python3 tools/pipeline.py run --dry-run          # qué haría y cuánto costaría
python3 tools/pipeline.py run --limit 20         # primera corrida acotada
python3 tools/pipeline.py next                   # el siguiente paso recomendado
```

## 4. Uso diario

```text
pipeline.py next  ->  run  ->  prepare  ->  revisar los PDF  ->  browser_apply  ->  vos presionás Submit
```

| Estado           | Qué significa                                               | Siguiente comando                              |
|------------------|-------------------------------------------------------------|------------------------------------------------|
| `NEW`            | Ingresada, sin puntuar                                      | `pipeline.py run --skip-ingest`                |
| `SHORTLISTED`    | Superó tu umbral                                            | `pipeline.py prepare --limit 3`                |
| `READY_TO_APPLY` | CV y carta listos y verificados                             | `browser_apply.py --job-id N`                  |
| `APPLIED`        | Enviada; empieza el enfriamiento de 30 días con esa empresa | `applications.py list`                         |
| `IGNORED`        | Descartada por una regla o por puntaje bajo                 | Ajustar `preferences:` y `run --refresh-stale` |

```bash
python3 tools/pipeline.py run                    # traer, puntuar y generar el digest
python3 tools/pipeline.py prepare --limit 3      # CV y carta para las 3 mejores
python3 tools/browser_apply.py --list            # qué está listo
python3 tools/browser_apply.py --job-id N        # abre el formulario, lo pre-llena y se detiene
python3 tools/browser_apply.py --job-id N --check   # revisa sin enviar nada
```

El sistema no inventa respuestas sobre visa, autorización de trabajo, patrocinio, reubicación o sueldo: usa solo las posturas (`stances`) que vos aprobaste en tu banco de respuestas y deja el resto para vos. Tampoco resuelve CAPTCHAs. Para ver y completar lo que falta:

```bash
python3 tools/answer_bank.py gaps                # preguntas que quedaron sin respuesta
python3 tools/answer_bank.py suggest --limit 5   # borradores a partir de tu perfil (requiere modelo)
python3 tools/answer_bank.py add --topics motivation --text "tu respuesta, en tus palabras"
```

El envío automático existe pero es opt-in y cada postulación pasa por varios controles: `--submit --confirm-company "Nombre exacto"` envía una sola postulación, y `--auto` envía las que superan todos los controles. Usalos recién cuando confíes en el resultado de `--check`.

## 5. Seguimiento

```bash
python3 tools/applications.py list               # todo lo enviado, con su línea de tiempo
python3 tools/application_tracker.py             # CSV en reports/ con respuestas detectadas en Gmail
```

Para leer Gmail definí `GMAIL_USER` y `GMAIL_APP_PASSWORD` en `.env`. El acceso es de solo lectura.

## 6. Usarlo con un agente de IA

Un agente puede conducir todo el flujo con los mismos comandos:

- Para cambiar de rol o armar la búsqueda desde cero, pedile al agente que siga `.claude/skills/role-setup/SKILL.md`. Investiga el rol con sus propias herramientas, crea el preset, lo valida y te muestra los cambios antes de aplicarlos. Sirve para cualquier rol, por ejemplo "QA tester".
- `python3 tools/agent_context.py --pretty` devuelve el estado en JSON, y `pipeline.py next` el próximo paso.
- `reports/last_run.json` guarda el resultado estructurado de la última corrida.
- Las reglas del proyecto para agentes están en `.kiro/steering/` y en `.claude/skills/quantum-pipeline/SKILL.md`.
- Para ejecutar un modelo local con aislamiento, ver [documents/AGENTES_LOCALES.md][agents].

## 7. Privacidad

Todo corre en tu máquina. Estos archivos contienen datos personales, están ignorados por git y no deben subirse a ningún repositorio público:

- `profile/master_profile.yaml`
- `job_search.db` y los archivos `-wal` y `-shm`
- `.env`
- `config/local/`
- `backups/`, `reports/` y `documents/applications/`

## 8. Problemas frecuentes

| Síntoma                                                                | Causa                                                             | Solución                                                       |
|------------------------------------------------------------------------|-------------------------------------------------------------------|----------------------------------------------------------------|
| `next` pide configurar el perfil, o `browser_apply` devuelve `blocked` | El perfil sigue siendo el de ejemplo ("Your Name")                | Completar `profile/master_profile.yaml` (paso 1)               |
| Todo se puntúa con `heuristic`                                         | No hay `OPENAI_API_KEY` ni servidor local                         | Es normal sin modelo; ver paso 3 para activar uno              |
| Aparecen ofertas que no son de tu rol                                  | Los defaults del repo siguen activos                              | `presets.py apply <rol>` y revisar `config/local/portals.yaml` |
| No entra ninguna oferta                                                | `require_keywords` demasiado estricto o regiones que no te sirven | Editar `config/local/portals.yaml`                             |
| `typst is not installed`                                               | Falta Typst                                                       | Instalarlo (macOS: `brew install typst`)                       |
| `LockHeld` o error de lock                                             | Otra corrida está activa o terminó mal                            | Esperar; si se colgó, borrar `.pipeline.lock`                  |
| Una oferta no pasa a `READY_TO_APPLY`                                  | Falló la verificación de PDF o de layout                          | Leer el log de `tailor.py`, corregir y volver a prepararla     |

## Referencias

- [config/PREFERENCES.md][prefs]: todas las claves de `preferences:`.
- [documents/AGENTES_LOCALES.md][agents]: modelos locales y aislamiento.
- [documents/PLAN_ONBOARDING.md][plan]: hoja de ruta para simplificar aún más la puesta en marcha.
- [.claude/skills/quantum-pipeline/SKILL.md][skill]: referencia completa de comandos y reglas del pipeline.

<!-- Links -->
[agents]: documents/AGENTES_LOCALES.md
[plan]: documents/PLAN_ONBOARDING.md
[prefs]: config/PREFERENCES.md
[skill]: .claude/skills/quantum-pipeline/SKILL.md
