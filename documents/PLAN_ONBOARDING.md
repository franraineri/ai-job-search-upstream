# Plan de onboarding: instanciar el proyecto para cualquier rol IT

Objetivo: que una persona nueva clone el repo, siga una secuencia guiada y en menos de 15 minutos tenga su perfil, una búsqueda configurada para su especialidad y un primer shortlist. Sin editar código y sin heredar datos de nadie.

## Criterios de éxito

- Clon limpio a primer shortlist en 15 minutos o menos, sin API key (heurística) o con Ollama local.
- Cero datos personales en archivos versionados.
- Cero términos quantum en prompts, búsquedas y CV generados para un perfil que no es quantum.
- El mismo flujo sirve a humanos (interactivo) y a agentes de IA (no interactivo, salida JSON).
- El perfil actual del dueño produce los mismos resultados que hoy (sin regresión).

## Estado actual: acoplamientos encontrados

|  #  | Hallazgo                                                         | Dónde                                                                                                               | Severidad  |
|-:-:-|------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------|------------|
|  1  | El primer uso crea el perfil del dueño del repo                  | `tools/profile_manager.py` (`get_default_profile`, `load_profile`)                                                  | Bloqueante |
|  2  | Identidad real en archivos versionados                           | `profile/master_profile.example.yaml`, `templates/typst/cv_template.typ`                                            | Bloqueante |
|  3  | Esquema y prompts miden fit quantum                              | `tools/ranker_schema.py`, `config/prompts.yaml`, columna `evaluations.quantum_fit_score`                            | Alta       |
|  4  | La heurística sin LLM usa listas quantum por defecto             | `tools/ranker.py` (`QUANTUM_KEYWORDS`, `SOFTWARE_KEYWORDS`, `HARDWARE_TRIGGERS`)                                    | Alta       |
|  5  | Búsqueda y empresas semilla solo quantum                         | `config/portals.yaml`, `config/companies.yaml`, `tools/company_sources.py`                                          | Alta       |
|  6  | La config del usuario vive en archivos versionados               | `config/portals.yaml`, `config/companies.yaml`                                                                      | Media      |
|  7  | No hay verificación de entorno ni asistente                      | faltan `tools/setup.py` y `tools/doctor.py`                                                                         | Alta       |
|  8  | Categorías de skills cerradas, sin QA, datos, móvil ni seguridad | `tools/profile_schema.py` (`SkillItem.category`), `tools/tailor.py`                                                 | Media      |
|  9  | Defaults quantum dentro del esquema del perfil                   | `tools/profile_schema.py` (`CandidateIdentity.title`, `LocationFlex.require_keywords`, docstring de `ScoringPrefs`) | Alta       |

Ya existen puntos de extensión que el plan reutiliza: `preferences.scoring.domain_keywords` y `skill_keywords`, `target_roles`, reglas `veto|penalty|off`, `import_linkedin.py`, `import_github.py`, `local_llm.sh` y `pipeline.py run --dry-run`.

## Arquitectura propuesta

El conocimiento de cada especialidad pasa de código a datos. Tres piezas nuevas:

- **Presets de rol** en `config/presets/<id>.yaml`: roles objetivo, términos de búsqueda, keywords de dominio y de skills, reglas por defecto y categorías de CV.
- **Overlay local** en `config/local/*.yaml` (ignorado por git): se mezcla sobre `config/portals.yaml` y `config/companies.yaml`. Evita que el usuario edite archivos versionados y choque con las actualizaciones.
- **Asistente** `tools/setup.py` y diagnóstico `tools/doctor.py`.

```text
git clone  ->  doctor.py  ->  setup.py  ->  pipeline.py run --dry-run  ->  pipeline.py run  ->  pipeline.py next
              (entorno)     (perfil +      (costo y alcance)             (primer shortlist)    (qué hacer ahora)
                             preset + LLM)
```

Forma de un preset:

```yaml
id: qa-testing
label: QA / Test automation
target_roles: [QA Engineer, SDET, Test Automation Engineer]
search_terms: ["QA Engineer remote", "SDET", "Test Automation Engineer"]
domain_keywords: [selenium, playwright, cypress, pytest, test plan, regression]
skill_keywords: [python, javascript, ci/cd, api testing, git]
rules: { hardware_lab: { mode: "off" }, research_phd: { mode: "off" } }
cv_categories: { Testing: [selenium, playwright, cypress, pytest] }
```

Presets iniciales:

| Preset             | Roles objetivo                          | Señales de dominio (ejemplos)                             |
|--------------------|-----------------------------------------|-----------------------------------------------------------|
| `backend`          | Backend Engineer, API Developer         | REST, gRPC, PostgreSQL, microservices, Kafka              |
| `frontend`         | Frontend Engineer, UI Developer         | React, Angular, TypeScript, accessibility, CSS            |
| `fullstack`        | Full Stack Engineer                     | Node, React, Python, SQL, CI/CD                           |
| `qa-testing`       | QA Engineer, SDET, Test Automation      | Selenium, Playwright, Cypress, pytest, test plans         |
| `devops-sre`       | DevOps, SRE, Platform Engineer          | Kubernetes, Terraform, AWS, observability, CI/CD          |
| `data-engineering` | Data Engineer, Analytics Engineer       | Spark, Airflow, dbt, SQL, warehouses                      |
| `mobile`           | iOS, Android, React Native Developer    | Swift, Kotlin, Flutter, app store                         |
| `security`         | Application Security, Security Engineer | OWASP, pentest, SAST, IAM                                 |
| `ml-ai`            | ML Engineer, AI Engineer                | PyTorch, LLM, MLOps, evaluation                           |
| `quantum`          | Quantum Software Engineer               | Qiskit, PennyLane, compilers (extraído del código actual) |
| `generic-it`       | Software Engineer                       | Base común cuando ningún preset encaja                    |

## Fases

| Fase | Entregable                                  | Esfuerzo | Estado                  |
|-:--:-|---------------------------------------------|-:------:-|-------------------------|
|  0   | Seguro para compartir (sin datos del dueño) |    S     | Hecha                   |
|  1   | Presets de rol y overlay de config local    |    M     | Hecha                   |
|  2   | Núcleo agnóstico de dominio                 |    L     | Pendiente de aprobación |
|  3   | `doctor.py` y `setup.py` guiado             |    L     | Pendiente               |
|  4   | Documentación para humanos y agentes        |    M     | Pendiente               |
|  5   | Validación con personas sintéticas          |    M     | Pendiente               |
|  6   | Distribución como template                  |    S     | Pendiente               |

Esfuerzo: S hasta 2 horas, M hasta 1 día, L hasta 2 días.

### Fase 0: seguro para compartir

Bloqueante. Hoy un clon nuevo crea el perfil del dueño y puede postular con su nombre.

- `get_default_profile()` pasa a una persona neutra; se agregan `is_placeholder_profile()` y `profile_needs_setup()`.
- `profile/master_profile.example.yaml` se regenera desde ese default (una sola fuente de verdad).
- `templates/typst/cv_template.typ` usa datos de muestra neutros.
- `browser_apply.run_apply` rechaza perfiles placeholder (`blocked`).
- `pipeline.py next` y `last_run.json` indican configurar el perfil como prioridad 0.
- `CandidateIdentity.title` deja de tener como default un título quantum.
- Un test comprueba que el ejemplo y el default no contienen identidad real.

Aceptación: en un clon limpio, `pipeline.py next` pide configurar el perfil y `browser_apply` no abre ningún formulario con el perfil placeholder.

### Fase 1: presets de rol y overlay local

- `tools/presets.py`: carga y valida `config/presets/*.yaml` con pydantic; comandos `list`, `show` y `apply`.
- 11 presets iniciales. El preset `quantum` se extrae de las constantes actuales con comportamiento idéntico.
- `tools/config_loader.py`: devuelve defaults mezclados con `config/local/<nombre>.yaml`. Lo adoptan `ingest_ats`, `ingest_jobspy` e `ingest_boards`. `config/local/` va al `.gitignore`.

Aceptación: elegir `qa-testing` genera términos de búsqueda de QA/SDET sin editar ningún yaml versionado.

Resultado: `tools/presets.py` (`list`, `show`, `new`, `validate`, `apply`, `--dry-run`, `--country`, `--no-profile`; presets propios en `config/local/presets/`) y el skill `.claude/skills/role-setup/SKILL.md`, un playbook para que un agente configure cualquier rol con herramientas generales, con camino manual si no hay scripts. Los filtros de ingesta comparan por subcadena, así que `validate` avisa de palabras clave cortas (`api` coincide con `rapid`) y se corrigieron las de los presets entregados, `tools/config_loader.py` (reglas: las listas reemplazan, `+clave` agrega) y 11 presets en `config/presets/`. `apply` deja un backup del perfil en `backups/`. Pendiente para la Fase 3: que el asistente pregunte país y regiones, porque `jobspy.regions` y `himalayas_country` siguen siendo los del autor hasta que se editan en `config/local/portals.yaml`.

### Fase 2: núcleo agnóstico de dominio

Refactor de varios archivos; se ejecuta solo con el plan aprobado.

- `QuantumJobEvaluation` pasa a `JobEvaluation` (con alias de compatibilidad). `quantum_fit_score` pasa a `domain_fit_score` y acepta ambos nombres con `AliasChoices`. La columna de la DB se conserva (decisión 1).
- La descripción del campo deja de decir "Quantum computing fit" y se refiere al dominio declarado en el perfil. Hoy el modelo recibe esa instrucción aunque el candidato sea de QA.
- `config/prompts.yaml`: "Quantum Software Engineering profile" y "specializing in Quantum Computing" pasan a `{{ candidate }}` y a la especialidad del perfil.
- `tools/ranker.py`: la heurística lee `domain_keywords`, `skill_keywords` y `hardware_triggers` del perfil o preset; las constantes quedan solo dentro del preset `quantum`.
- `tools/profile_schema.py`: `LocationFlex.require_keywords` y la descripción de `ScoringPrefs` dejan de asumir quantum. (`CandidateIdentity.title` ya se corrigió en la Fase 0.)
- `tools/profile_schema.py`: `SkillItem.category` deja de ser un `Literal` cerrado (hoy incluye 'Quantum Computing' y no tiene Testing, Data, Mobile ni Security); se valida contra las categorías del preset y acepta texto libre.
- `tools/tailor.py`: categorías de skills desde el preset.
- `company_sources.py` y `ats_prober.py`: las fuentes quantum (Wikipedia, qubitsok) pasan a opt-in por preset.

Aceptación: `test_ranker_*`, `test_preferences`, `test_llm` y `test_tailor_and_apply` en verde; el perfil del dueño obtiene los mismos scores (`tools/eval_ranker.py`).

### Fase 3: `doctor.py` y `setup.py`

`tools/doctor.py` verifica Python 3.10 o superior, venv y dependencias, Playwright y Chrome, Typst, Ollama (opcional), `.env`, perfil y versión del esquema de la DB. Imprime el comando exacto que arregla cada fallo y admite `--json`.

`tools/setup.py` conduce estos pasos:

1. Idioma y región: ES o EN, países desde donde trabaja, remoto o híbrido.
2. Rol: elegir de 1 a 3 presets.
3. Datos propios: PDF del CV, export de LinkedIn, usuario de GitHub o entrevista guiada. Genera `profile/master_profile.yaml`.
4. LLM: API compatible con OpenAI, Ollama local (`local_llm.sh`) o solo heurística.
5. Reglas: salario mínimo, tipos de empleo, restricciones de ubicación (`preferences:`).
6. Prueba: `pipeline.py run --dry-run` y una primera corrida acotada con `--limit`.
7. Resumen y siguiente paso (`pipeline.py next`).

Modo no interactivo para agentes: `python tools/setup.py --preset qa-testing --cv cv.pdf --github usuario --llm heuristic --yes --json`. Es idempotente, hace backup antes de escribir y no sobrescribe sin `--force`.

Aceptación: de un clon limpio a un shortlist en 15 minutos o menos, medido con un perfil de prueba.

### Fase 4: documentación

- `GETTING_STARTED.md` en español e inglés.
- Quick start del README reducido a tres comandos.
- Guía por rol: qué cambia cada preset y cómo ajustarlo.
- Solución de problemas y FAQ de privacidad (qué queda en la máquina del usuario).
- `.kiro/steering` y `quantum-pipeline/SKILL.md` actualizados para que un agente pueda conducir el setup.

### Fase 5: validación con personas sintéticas

Liviana, para no frenar el flujo funcional. Un script `tools/selftest.py` con tres perfiles sintéticos (QA, backend, data) ejecuta el setup no interactivo y una corrida con datos de prueba, sin red. Comprueba shortlist no vacío, cero términos quantum y CV compilado.

### Fase 6: distribución

- Publicar un repo template como snapshot sin historial personal.
- CI con tests y el guard de datos personales.
- Actualización desde upstream sin tocar `profile/` ni `config/local/`.

## Riesgos

| Riesgo                                         | Mitigación                                                                                                      |
|------------------------------------------------|-----------------------------------------------------------------------------------------------------------------|
| Regresión en el perfil actual del dueño        | El preset `quantum` replica las constantes actuales; comparar scores con `tools/eval_ranker.py` antes y después |
| Migración de la DB con datos reales            | Mantener la columna y leerla por alias; si se renombra, `backup_db` previo y migración reversible               |
| Enviar un formulario con el perfil placeholder | Guard en `browser_apply.run_apply` (Fase 0)                                                                     |
| Presets de baja calidad para un rol            | Medir con el gold set (`tools/gold.py`); aceptar mejoras por PR                                                 |
| Datos personales en el historial de git        | Publicar el template como snapshot sin historial (Fase 6)                                                       |

## Orden y dependencias

```text
Fase 0 -> Fase 1 -> Fase 2 -> Fase 3 -> Fase 4 -> Fase 5 -> Fase 6
                      \__ pueden avanzar en paralelo si hay dos personas __/
```

## Decisiones abiertas

1. **Columna de la DB.** Recomendado: mantener `evaluations.quantum_fit_score` como nombre de almacenamiento y leerla como `domain_fit_score`. Renombrarla exige una migración sobre una base con datos reales.
2. **Distribución.** Recomendado: repo template nuevo como snapshot (como el backup), no este fork, porque su historial contiene datos personales.
3. **Idioma de la documentación.** Recomendado: español e inglés.
4. **Perfil ausente.** Recomendado: seguir creando un placeholder neutro (nada se rompe) más el guard de envío de la Fase 0.
