# Agentes locales con Ollama

Dos modos de uso completamente separados. Nunca se activan juntos.

---

## Modo A — Postulador

**Propósito:** ranking de jobs, revisión de cover letter, respuestas de formularios.
**Modelo:** `qwen2.5:7b-instruct` (ya instalado, ~4.7 GB).
**Sandbox:** sí — el proceso no puede leer tu repositorio ni salir a internet.

### Qué puede hacer

- Evaluar el fit de un job posting (score 0–10)
- Revisar una cover letter ensamblada y reportar problemas
- Combinar entradas del answer bank en el idioma del formulario

### Qué no puede hacer

- Leer ni modificar archivos del repositorio
- Acceder a internet durante el serving
- Editar código ni configuración

### Setup (una sola vez)

```bash
brew install ollama           # si no está instalado
tools/local_llm.sh setup      # descarga el modelo (~4.7 GB)
tools/local_llm.sh verify     # todas las líneas deben decir BLOCKED
```

### Uso por sesión

```bash
tools/local_llm.sh start                      # arranca el servidor sandboxed
eval "$(tools/local_llm.sh env)"              # apunta el ranker al servidor local
python tools/pipeline.py run --dry-run        # verifica antes de gastar tokens
python tools/pipeline.py run --max-cost 0     # corre sin límite de costo (es gratis)
tools/local_llm.sh stop                       # detiene el servidor
```

### Limitaciones conocidas

Los scores del modelo 7B son más gruesos que los de GPT-4o-mini: vienen en escalones
(0, 1.5, 2.5, 3.5, 4.5, 6.5, 7.5), roles similares pueden recibir veredictos opuestos,
y las reglas de texto libre ("on-site") se aplican de forma más laxa.
Revisá el shortlist manualmente antes de tailorear.

---

## Modo B — Programador

**Propósito:** edición de código, refactors, tests, mejoras del pipeline.
**Modelo:** `qwen2.5-coder:7b` (hay que descargarlo, ~4.7 GB).
**Sandbox:** no — necesita leer y escribir archivos del proyecto.

### Qué puede hacer

- Leer y editar archivos en `tools/`, `tests/`, `config/`
- Correr tests y verificar el resultado
- Proponer refactors dentro del scope del backlog

### Qué no puede hacer

- Leer `profile/master_profile.yaml` ni `job_search.db` (PII y datos personales)
- Correr `browser_apply.py` ni ningún comando que interactúe con formularios
- Activarse al mismo tiempo que el Modo A

### Setup (una sola vez)

```bash
tools/dev_agent.sh setup    # descarga qwen2.5-coder:7b
```

### Uso por sesión

```bash
tools/dev_agent.sh start                      # arranca el servidor local (sin sandbox)
eval "$(tools/dev_agent.sh env)"              # apunta herramientas al servidor
# trabajar con el agente programador (Kiro, Cursor, Continue, etc.)
tools/dev_agent.sh stop
```

### Configuración en Kiro

En `.kiro/settings/mcp.json` del workspace, podés apuntar Kiro al servidor local
cuando el Modo B está activo:

```json
{
  "mcpServers": {}
}
```

Kiro usa `OPENAI_BASE_URL` y `OPENAI_API_KEY` del entorno. Con `dev_agent.sh env`
activo en la misma shell, Kiro envía las llamadas al modelo local.

### Configuración en Continue.dev (VS Code)

```json
{
  "models": [
    {
      "title": "ai-job-search coder",
      "provider": "ollama",
      "model": "qwen2.5-coder:7b",
      "contextLength": 32768,
      "systemMessage": "You are a Python developer working on the ai-job-search pipeline. Read .kiro/steering/ before making changes. Never read profile/master_profile.yaml or job_search.db."
    }
  ]
}
```

---

## Confinamiento al repositorio

Cualquier agente local que trabaje en este proyecto opera dentro de tres capas de restricción,
todas activas a la vez:

```
Capa 1 — OS (sandbox-exec)
  El servidor Ollama corre dentro de config/agent-workspace-sandbox.sb:
  - Puede leer/escribir solo dentro del root del proyecto.
  - No puede acceder a nada más bajo /Users (dotfiles, SSH keys, otros repos).
  - Red restringida a loopback (127.0.0.1). Sin acceso a internet.
  - Aplica a: local_llm.sh (Modo A) y dev_agent.sh (Modo B).

Capa 2 — Subprocesos (sandboxed_run.sh)
  Cualquier comando que el agente necesite ejecutar corre a través de:
    tools/sandboxed_run.sh <comando>
  Aplica el mismo sandbox de Capa 1 al proceso hijo. Bloquea además:
  - profile/master_profile.yaml (PII)
  - job_search.db + wal + shm (datos personales)
  - .env (API keys y secretos)
  - backups/ y documents/applications/ (datos de postulaciones)

Capa 3 — Herramientas de Kiro (hook)
  El hook .kiro/hooks/workspace-boundary.sh intercepta cada llamada a
  read_file, fs_write, str_replace, execute_bash antes de que se ejecute.
  Bloquea con exit 2 (Kiro cancela la operación) si:
  - El path está fuera del root del proyecto.
  - El path apunta a un archivo PII o secreto dentro del proyecto.
```

Verificación del Modo B:

```bash
tools/dev_agent.sh verify   # todas las líneas deben decir BLOCKED o ALLOWED según lo esperado
```

---

## Regla de separación

Los dos modos NO deben correr al mismo tiempo porque:

- El postulador usa el puerto `11434`. El programador también usaría `11434`. Se pisarían.
- El postulador opera datos personales (profile, DB). El programador opera código. Mezclarlos
  crea riesgo de que el contexto del agente coder incluya PII accidentalmente.
- Los modelos son diferentes: `qwen2.5:7b-instruct` está optimizado para seguir instrucciones
  estructuradas (JSON schemas); `qwen2.5-coder:7b` está optimizado para razonar sobre código.

Verificá con `tools/local_llm.sh status` o `tools/dev_agent.sh status` antes de activar
el otro modo.

---

## Comparación rápida

| Aspecto | Postulador (A) | Programador (B) |
|---------|---------------|-----------------|
| Modelo | `qwen2.5:7b-instruct` | `qwen2.5-coder:7b` |
| Sandbox | Sí | No |
| Lee archivos del repo | No | Sí (excepto PII) |
| Lee `master_profile.yaml` | Solo en RAM via pipeline | No |
| Acceso a internet | No (solo loopback) | No (opcional) |
| Puede editar código | No | Sí |
| Puede correr `browser_apply` | No (lo llama el pipeline) | No |
| Puerto | 11434 | 11434 (exclusivo) |
