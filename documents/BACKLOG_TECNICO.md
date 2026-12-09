# Backlog técnico — ai-job-search

Tareas pendientes ordenadas por impacto estimado y secuencia lógica de ejecución.
Cada ítem incluye alcance, archivos afectados y criterio de aceptación.

---

## 1. Optimizaciones en el pipeline de procesos

**Objetivo:** reducir latencia y costo total por ejecución; mejorar tolerancia a fallos.

**Áreas a analizar:**

- `tools/pipeline.py` — el orquestador no tiene reintentos individuales por paso; un error en `ingest_ats` aborta el resto. Agregar manejo de excepciones por etapa con estado parcial persistido.
- `tools/ranker.py` — cada job hace una llamada LLM completa aunque ya haya sido evaluado. Verificar si el hash de preferencias + hash de descripción puede usarse como clave de caché para evitar re-evaluar postings idénticos en runs sucesivos.
- Ingesta duplicada: `ingest_ats.py`, `ingest_jobspy.py` y `ingest_crawl.py` podrían lanzarse en paralelo con `asyncio` o `ThreadPoolExecutor` en lugar de secuencialmente.
- `tools/db.py` — validar que los índices SQLite cubren los accesos más frecuentes (`status`, `job_key`, `created_at`).
- Revisar el `FIT_LADDER` en `tailor.py`: actualmente tiene 10 intentos de compilación secuenciales. Podría cortar antes si el PDF pasa el layout check.

**Criterio de aceptación:** una ejecución `pipeline.py run` sobre el mismo conjunto de jobs no relanza LLM calls para postings ya evaluados con el mismo hash de preferencias. Los pasos de ingesta corren en paralelo sin condiciones de carrera en la DB.

---

## 2. Mejoras de prácticas de código

**Objetivo:** consistencia, mantenibilidad y alineación con los estándares del proyecto.

**Puntos concretos:**

- Varias funciones en `browser_apply.py` y `form_probe.py` superan 60 líneas. Extraer helpers con nombres semánticos.
- `tools/llm.py` tiene lógica de retry y lógica de pricing mezcladas. Separar en clases o módulos con responsabilidad única.
- Tipado incompleto: algunas funciones en `preferences.py`, `net.py` y `page_decode.py` retornan `Any` donde el tipo es conocido. Completar anotaciones.
- Remover prints de debug (`print(...)`) remanentes; usar exclusivamente `logger.*` del módulo `tools/logger.py`.
- `config/prompts.yaml` tiene el `user_prompt_template` del `tailor` sin variable `{{ cover_letter_language }}` — revisar si el idioma se inyecta o no.
- Agregar `__all__` a los módulos públicos de `tools/` para hacer explícita la API expuesta.
- Unificar el patrón de carga del `.env`: hoy está duplicado en `ranker.py` y `pipeline.py`; debería estar solo en `tools/llm.py` o en un módulo de bootstrap.

**Criterio de aceptación:** `ruff check tools/` y `mypy tools/` pasan sin errores nuevos. No quedan `print()` fuera de `logger.py`.

---

## 3. Reducción de tokens LLM — contexto justo + datos estructurados

**Objetivo:** hacer más precisa, rápida y económica cada llamada LLM inyectando solo el contexto estrictamente necesario.

**Estado actual — qué usa LLM hoy:**

| Módulo | Propósito | Tokens estimados por llamada |
|--------|-----------|------------------------------|
| `ranker.py` | Evalúa fit de cada job posting | Alto (perfil + preferencias + descripción completa) |
| `cover_letter.py` | Revisa la carta generada | Medio (carta completa) |
| `answer_bank.py` | Combina entradas del banco para responder preguntas del form | Bajo-medio |
| `tailor.py` → `compose_letter` | Recibe recomendaciones del ranker para tailoring | Medio |

**Mejoras propuestas:**

- **Ranker:** el `system_prompt` incluye el perfil completo en texto plano. Reemplazar por una versión comprimida: solo `skills_used` del perfil, el resumen de `career_objective`, y las `preferences`. La descripción del job debería truncarse a ~1500 tokens (la señal útil está en las primeras secciones). Medir si el score cambia.
- **Answer bank:** el LLM recibe todos los `bank_entry` del topic. Implementar un pre-filtro por similitud de keywords (ya hay lógica de STOPWORDS/regex en el módulo) antes de pasarlos al modelo, limitando a los 3 más relevantes.
- **Cover letter review:** la revisión LLM en `cover_letter.py` recibe la carta entera; podría recibir solo los bullets de evidencia + las primeras dos oraciones del opening para detectar inconsistencias, sin re-leer la carta completa.
- **Contexto estructurado:** crear un helper `build_ranked_context(profile, job, max_tokens)` en `tools/preferences.py` que arme el payload de forma determinista, con límite de tokens configurable, para todos los callers LLM.
- **Q&A, cover letters anteriores como few-shot:** los archivos en `documents/applications/` y el `answer_bank` del perfil son ground truth ya aprobado. Inyectarlos como ejemplos few-shot en el prompt del `answer_bank` en lugar de dejar que el modelo improvise el tono.

**Criterio de aceptación:** costo por run reducido ≥ 20% sin degradación del score promedio medida con `tools/eval_ranker.py`. El helper `build_ranked_context` tiene test unitario con fixture de perfil y job sintéticos.

---

## 4. Autocompletado en el idioma de la postulación

**Objetivo:** garantizar que la cover letter, el CV y las respuestas del form se generan en el idioma correcto según el job posting.

**Estado actual:**

- `answer_bank.py` detecta idioma parcialmente (`STOPWORDS` por idioma y `YES_WORDS`/`NO_WORDS`), pero la detección depende del texto de la pregunta individual, no del idioma global del posting.
- `cover_letter.py` no recibe el idioma detectado del job como parámetro explícito.
- El `system_prompt` del `tailor` en `config/prompts.yaml` no instruye al modelo sobre el idioma de salida.

**Cambios requeridos:**

- Agregar campo `detected_language: str` (código ISO 639-1) a la tabla `jobs` en la DB, populado en ingesta a partir del título y descripción.
- Exponer `detected_language` en el payload que recibe `compose_letter` y el `answer_bank`. Si es `None`, default `"en"`.
- En `config/prompts.yaml`, agregar la instrucción al `tailor.system_prompt`:
  ```
  The application language is {{ language }}. Write all output in that language.
  ```
- Verificar que el template Typst del CV y la cover letter soporta los caracteres del idioma detectado (acentos, ñ, ç, umlauts). El `lang:` del `page_setup` en `tailor.py` está hardcodeado a `"en"`.
- Agregar un test de smoke en `tests/` que corra `compose_letter` con `detected_language="es"` y verifique que el output no contiene frases en inglés.

**Criterio de aceptación:** una postulación a un job con descripción en español produce cover letter, respuestas del form y sección del CV en español. El test de smoke pasa.

---

## 5. Mejoras de usabilidad

**Objetivo:** reducir la fricción para el uso diario, especialmente en el flujo HITL (human-in-the-loop).

**Mejoras identificadas:**

- **Digest más escaneable:** `pipeline.py digest` imprime texto plano. Agregar una tabla resumen con columnas `company | title | score | location | portal | status` y un bloque de los comandos exactos de tailoring al final.
- **`pipeline.py status` más informativo:** incluir el costo LLM acumulado de la semana, número de jobs por status, y advertencia si el modelo configurado cambió de precio desde la última run.
- **`browser_apply.py --check`:** el output actual es verboso; resumirlo como una tabla de checks `[OK/WARN/FAIL]` legible en 10 segundos.
- **Autocompletar el CLI:** agregar un script de completions para `zsh`/`bash` para `pipeline.py`, `ranker.py` y `browser_apply.py` (argparse tiene soporte vía `argcomplete`).
- **Gaps del answer bank visibles en el digest:** si hay preguntas sin respuesta registradas (`answer_bank.py gaps`), incluirlas al final del digest para que el candidato las complete antes de aplicar.
- **Modo `--dry-run` más detallado en `tailor.py`:** mostrar qué bullets del perfil se seleccionarían y qué keywords del job se matchearían, sin compilar el PDF.

**Criterio de aceptación:** `pipeline.py digest` muestra tabla + comandos. `browser_apply.py --check` muestra tabla de checks en < 20 líneas. Los gaps del answer bank aparecen en el digest cuando existen.

---

## 6. Actualización del índice de Graphify

**Objetivo:** mantener el grafo de código sincronizado con el estado actual del repositorio.

**Pasos:**

```bash
# Desde el root del proyecto
koda graphify /Users/you/devTools/ai-job-search
```

O desde el chat de Kiro:

```
graphify_reindex
```

**Verificación:** correr `graphify_status` y confirmar que el timestamp es posterior al último commit. Revisar que `tools/answer_bank.py`, `tools/llm.py` y `tools/pipeline.py` aparecen indexados con sus símbolos correctos en `GRAPH_REPORT.md`.

**Nota:** el `.graphifyignore` actual excluye `__pycache__`, `.venv` y `backups/` — verificar que `documents/applications/` también esté excluido para no indexar PDFs.

---

## 7. Actualización del README

**Objetivo:** que el README refleje el estado real del proyecto, especialmente los cambios desde el fork original.

**Secciones a revisar o agregar:**

- **Quick start:** verificar que los comandos listados coinciden con los de `tools/pipeline.py` y `.claude/commands/`.
- **Pipeline diagram:** si el flujo actual difiere del SVG `assets/readme/route.svg` (p.ej. se agregaron pasos o se renombraron comandos), actualizar el diagrama o la descripción textual.
- **Configuración del perfil:** documentar los campos nuevos que se hayan agregado a `profile/master_profile.example.yaml` que no estén en el README.
- **LLM cost expectations:** actualizar los números de costo estimado por run si el modelo por defecto (`DEFAULT_MODEL` en `tools/llm.py`) cambió.
- **Known limitations:** agregar nota sobre el idioma hardcodeado a `"en"` en el template Typst (hasta que la tarea #4 esté resuelta).
- **Instrucciones de setup local:** verificar que coinciden con `SETUP.md` y que no hay duplicación desincronizada entre ambos.

**Criterio de aceptación:** un nuevo usuario puede seguir el README desde cero y llegar a `pipeline.py run` sin consultar otra fuente.

---

## 8. Instructivo operativo de uso del proyecto

**Objetivo:** documento de referencia rápida para el uso cotidiano, separado del README (que es para onboarding).

**Formato sugerido:** `documents/GUIA_OPERATIVA.md`

**Contenido:**

```
1. Configuración inicial (una sola vez)
   - Requisitos: Python 3.12, Typst, Playwright, API key OpenAI/Anthropic
   - Clonar, copiar .env.example → .env, completar API key
   - Copiar master_profile.example.yaml → profile/master_profile.yaml y completar
   - python tools/pipeline.py status  (verifica que todo carga)

2. Flujo semanal
   - python tools/pipeline.py run           → ingesta + ranking + digest
   - Revisar el digest; seleccionar jobs a tailorear
   - python tools/tailor.py --job-id <id>   → genera CV + cover letter
   - Revisar los PDFs en documents/applications/
   - python tools/browser_apply.py --job-id <id>  → abre el form y pre-rellena
   - Revisar el form manualmente y hacer Submit

3. Gestión del answer bank
   - python tools/answer_bank.py gaps       → preguntas sin respuesta
   - python tools/answer_bank.py add ...    → agregar respuesta aprobada
   - python tools/answer_bank.py audit      → consistencia con el perfil

4. Seguimiento
   - python tools/audit_applications.py     → estado de cada aplicación
   - Actualizar outcomes en la DB después de cada entrevista

5. Configuración avanzada
   - Screening rules: profile/master_profile.yaml → preferences:
   - Modelos y budget: .env → OPENAI_MODEL, LLM_BUDGET_USD
   - Portales activos: config/portals.yaml
   - Prompts: config/prompts.yaml
```

**Criterio de aceptación:** el instructivo está en `documents/GUIA_OPERATIVA.md`, cubre el flujo completo sin asumir conocimiento previo del código, y hace referencia a los archivos exactos a editar en cada paso.

---

## Orden de ejecución recomendado

```
Tarea 6 (Graphify)  →  Tarea 2 (código)  →  Tarea 3 (LLM)
                                            →  Tarea 4 (idioma)
                                            →  Tarea 1 (pipeline)
Tarea 5 (usabilidad)  →  Tarea 7 (README)  →  Tarea 8 (instructivo)
```

Las tareas 3 y 4 comparten cambios en `config/prompts.yaml` y en la capa de contexto: conviene hacerlas juntas o en la misma rama. Las tareas 7 y 8 son documentación pura y pueden hacerse en paralelo con cualquier otra.
