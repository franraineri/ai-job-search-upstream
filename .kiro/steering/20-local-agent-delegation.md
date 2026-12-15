# Delegación a agentes locales — eficiencia de tokens

Este proyecto tiene herramientas propias y dos agentes Ollama que ejecutan trabajo sin consumir
tokens de Kiro. La regla es simple: si existe un comando que resuelve la pregunta, corrélo y
leé el output en vez de razonar sobre los datos tú mismo.

## Inicio de sesión — siempre primero

```bash
python tools/agent_context.py --pretty   # estado completo en JSON, una sola llamada
```

Si el pipeline corrió recientemente, leer `reports/last_run.json` es equivalente y más rápido.
No leas `job_search.db` directamente. No corras `pipeline.py status` si ya corriste `agent_context.py`.

---

## Cuándo delegar al Modo A (Postulador)

El Modo A (`tools/local_llm.sh`) evalúa y procesa jobs. Kiro no debe hacer ese trabajo.

| Si el usuario pide                  | Hacé esto                                                                                      |
|-------------------------------------|------------------------------------------------------------------------------------------------|
| Rankear jobs nuevos                 | `tools/local_llm.sh start && eval "$(tools/local_llm.sh env)" && python tools/pipeline.py run` |
| Qué hacer ahora                     | `python tools/pipeline.py next`                                                                |
| Ver jobs shortlisted                | `python tools/agent_context.py --pretty`                                                       |
| Re-rankear con nuevas preferencias  | `python tools/pipeline.py run --skip-ingest --refresh-stale`                                   |
| Tailorear una postulación           | `python tools/tailor.py --job-id N`                                                            |
| Ver jobs listos para aplicar        | `python tools/pipeline.py status` (muestra lista con comandos)                                 |
| Ver fallos registrados              | `python -m tools failures --owner agent --json`                                                |
| Terminar una corrida interrumpida   | `python -m tools resume`                                                                       |
| Leer un formulario sin abrir Chrome | `python tools/form_schema.py --job-id N`                                                       |
| Ver gaps del answer bank            | `python tools/answer_bank.py gaps`                                                             |
| Generar respuestas para gaps        | `python tools/answer_bank.py suggest --limit 5`                                                |

Nunca evalúes el fit de un job posting tú mismo. Eso lo hace `ranker.py` con el perfil del
candidato. Si no hay API key, el heurístico en `ranker.py` corre automáticamente.

---

## Cuándo delegar al Modo B (Programador)

El Modo B (`tools/dev_agent.sh`) corre comandos confinados al proyecto. Usalo para verificar
cambios en vez de especular sobre si funcionarían.

| Después de cambiar                 | Verificá con                                                                                                             |
|------------------------------------|--------------------------------------------------------------------------------------------------------------------------|
| Cualquier archivo en `tools/`      | `.venv/bin/python -m unittest discover -s tests -t .` (directo: el sandbox bloquea `git init` en /tmp y rompe ~63 tests) |
| `config/prompts.yaml`              | `.venv/bin/python tools/lint_skills.py`                                                                                  |
| `tools/ranker.py` o `tools/llm.py` | `.venv/bin/python -m unittest tests.test_ranker_and_ingestion`                                                           |
| `tools/db.py`                      | `.venv/bin/python tools/db.py --check`                                                                                   |
| Cualquier cambio                   | `.venv/bin/python tools/agent_context.py` (verifica que el proyecto carga)                                               |

Leé el output. No especules.

---

## Patrón de trabajo para código

```
1. python tools/agent_context.py         → estado actual
2. graphify_explore <símbolo>            → entender el código sin leer archivos
3. hacer el cambio                        → una o dos herramientas de edición
4. .venv/bin/python -m unittest <test>  → verificar
5. si falla: leer solo el error           → corregir y volver a 4
```

---

## Qué NO delegar

| Tarea                                        | Razón                                                    |
|----------------------------------------------|----------------------------------------------------------|
| Diseño de arquitectura o refactors complejos | Requieren contexto amplio — Kiro                         |
| Decisiones que afectan varios módulos        | Idem                                                     |
| Evaluar si un job posting es bueno           | Eso es `ranker.py`, no Kiro                              |
| Escribir código nuevo desde cero con el 7B   | El modelo comete errores que cuestan más tokens corregir |

---

## Cheatsheet rápido

```bash
python tools/agent_context.py --pretty                                     # estado del pipeline
python tools/pipeline.py next                                              # qué hacer ahora
python tools/pipeline.py status                                            # READY_TO_APPLY con comandos
.venv/bin/python -m unittest discover -s tests -t .                        # suite completa
python -m tools --help                                                     # punto de entrada único (run, next, status, ...)
python -m tools schedule status                                            # corrida diaria launchd
git -C . log --oneline -10                                                 # cambios recientes
tools/local_llm.sh status && tools/dev_agent.sh status                    # qué agente está activo
```
