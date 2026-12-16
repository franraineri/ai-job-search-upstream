# Referencia de comandos — ai-job-search

Todos los comandos se ejecutan desde la raíz del repositorio.
El estado actual del pipeline en cualquier momento:

```bash
python tools/agent_context.py --pretty
python tools/pipeline.py next
```

---

## Punto de entrada único y corrida diaria
```bash
python -m tools --help                      # lista de comandos (run, next, status, prepare, rank, gmail, queue, ...)
python -m tools run                         # equivale a python tools/pipeline.py run
python -m tools prepare --limit 3           # los argumentos pasan tal cual a la herramienta
python -m tools schedule install --dry-run  # muestra el agente launchd sin instalarlo
python -m tools schedule install --hour 9   # corrida diaria: ingesta + ranking + digest (nunca envía postulaciones)
python -m tools schedule status
python -m tools schedule uninstall
```
La caché HTTP de las ingestas vive en `.cache/http` (se desactiva con `AI_JOB_SEARCH_HTTP_CACHE=off`; vida por defecto 30 min con `AI_JOB_SEARCH_HTTP_CACHE_TTL`).
---
## Pipeline principal

```bash
# Correr todo: ingestar + rankear + resolver links ATS + sincronizar Gmail
python tools/pipeline.py run

# Solo una fuente (ats | jobspy | boards | crawl)
python tools/pipeline.py run --sources boards
python tools/pipeline.py run --sources ats boards

# Sin ingestión — solo rankear lo que ya está en la base
python tools/pipeline.py run --skip-ingest

# Re-rankear postings que fueron evaluados con preferencias viejas
python tools/pipeline.py run --skip-ingest --refresh-stale

# Ver qué acción tomar ahora
python tools/pipeline.py next

# Ver estado general: conteos, READY_TO_APPLY, gasto LLM
python tools/pipeline.py status

# Ver las últimas oportunidades shortlisted
python tools/pipeline.py digest

# Preparar documentos (CV + carta) para los N mejores shortlisted
python tools/pipeline.py prepare --limit 5
```

---

## Postulaciones

```bash
# Listar todas las postulaciones enviadas con su stage actual
python tools/applications.py list

# Ver el historial completo en JSON
python tools/applications.py list --json

# Registrar manualmente un avance de stage (ACKNOWLEDGED, SCREENING, INTERVIEW, OFFER, REJECTED…)
python tools/applications.py stage --application-id 189 --stage INTERVIEW
python tools/applications.py stage --application-id 189 --stage REJECTED --notes "No fit"

# Verificar si ya postulaste a un puesto antes de aplicar
python tools/applications.py check --job-id 456
# Postular por el formulario abierto de una empresa (config/open_applications.yaml) y por Braintrust
python -m tools form apply --company qBraid
python -m tools braintrust list
python -m tools braintrust backfill      # pasa lo enviado antes a la base (registro único)
```

---

## Gmail — seguimiento y borradores

```bash
# Verificar credenciales IMAP (requiere GMAIL_USER y GMAIL_APP_PASSWORD en .env)
python tools/gmail_inbox.py check

# Sincronización completa: detecta respuestas, registra eventos en la DB, crea borradores
python tools/gmail_sync.py

# Vista previa sin escribir nada (ni DB ni Gmail)
python tools/gmail_sync.py --dry-run

# Limitar a una sola empresa
python tools/gmail_sync.py --company Nortal

# CSV actualizado de todas las postulaciones con estado Gmail + enviarlo por email
python tools/application_tracker.py
python tools/application_tracker.py --send-to you@example.com

# CSV sin consultar Gmail (columnas de respuesta en N/D)
python tools/application_tracker.py --no-gmail

# Preparar borrador de respuesta para un mail de REQUEST/INTERVIEW (vista + subir a Drafts)
python tools/draft_reply.py --application-id 189

# Solo ver el borrador sin subirlo a Gmail
python tools/draft_reply.py --dry-run --application-id 189

# Generar borradores para todos los mails pendientes de respuesta
python tools/draft_reply.py
```

---

## Ranker

```bash
# Evaluar postings NEW con LLM
python tools/ranker.py

# Evaluar un posting específico
python tools/ranker.py --job-id 456

# Vista previa sin modificar la base
python tools/ranker.py --dry-run

# Re-evaluar postings ya evaluados (cuando cambian las preferencias)
python tools/ranker.py --reevaluate
```

---

## Tailoring — CV y carta de presentación

```bash
# Generar CV + carta para los N mejores shortlisted
python tools/tailor.py --limit 5

# Para un job específico
python tools/tailor.py --job-id 456

# Re-tailorear aunque ya tenga documentos
python tools/tailor.py --job-id 456 --redo

# Vista previa de qué se generaría
python tools/tailor.py --dry-run --limit 3
# Revisar el CV generado contra el aviso: qué cubre, qué falta en el perfil y qué preguntas responder
python -m tools review --job-id 456
# Un solo PDF con todos los certificados (documents/diplomas)
python -m tools certs
```

---

## Formularios y aplicación asistida

```bash
# Pre-rellenar formulario y detenerse antes del Submit (abre Chrome)
python tools/browser_apply.py --job-id 456

# Listar todos los READY_TO_APPLY con sus comandos
python tools/browser_apply.py --list

# Revisar pre-flight antes de aplicar (checks sin abrir el navegador)
python tools/preflight.py --job-id 456

# Ver preguntas del formulario sin respuesta en el banco
python tools/answer_bank.py gaps

# Generar respuestas candidatas para los gaps (usa LLM)
python tools/answer_bank.py suggest --limit 5
```

---

## Gold set y evaluación de calidad

```bash
# Resumen del gold set (labels humanos para calibrar el ranker)
python tools/gold.py summary

# Ver la cola de postings sin label
python tools/gold.py queue

# Etiquetar un posting manualmente
python tools/gold.py label --job-id 456 --label good
python tools/gold.py label --job-id 456 --label bad
```

---

## Descubrimiento de empresas y ATS

```bash
# Buscar qué ATS usa una empresa y agregarla a companies.yaml
python tools/ats_prober.py "Acme Corp" --add

# Explorar empresas de computación cuántica desde Wikipedia
python tools/ats_prober.py --wikipedia --add

# Explorar startups de YC con roles remotos
python tools/ats_prober.py --yc --add
```

---

## Utilidades

```bash
# Snapshot JSON del estado del pipeline (usar al inicio de sesión)
python tools/agent_context.py --pretty

# Ver el último run en detalle
cat reports/last_run.json | python -m json.tool | head -60

# Tests unitarios (rápido, en paralelo: python -m pytest tests -q -n 6)
python -m unittest discover -s tests -t .
# Corridas reanudables y fallas registradas
python -m tools checkpoint status auto_quantum
python -m tools failures
# Dashboard HTML y evaluación del ranker
python -m tools report
python -m tools eval

# Lint de skill frontmatter
python tools/lint_skills.py
```

---

## Variables de entorno mínimas (`.env`)

```bash
OPENAI_API_KEY=...           # o ANTHROPIC_API_KEY / GEMINI_API_KEY
AI_JOB_SEARCH_MODEL=gpt-4o-mini
GMAIL_USER=tu@gmail.com
GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx   # App Password de Google, no tu contraseña real
```
