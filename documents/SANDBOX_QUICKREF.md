# Sandbox de agentes locales — referencia rápida

## Cómo está construido

Tres capas independientes, todas activas cuando un agente trabaja en el repo:

```
┌─────────────────────────────────────────────────────────────┐
│  Capa 3 — Hook de Kiro (.kiro/hooks/workspace-boundary.sh)  │
│  Intercepta read_file, fs_write, str_replace, execute_bash  │
│  antes de ejecutarlos. Bloquea paths fuera del proyecto     │
│  y archivos PII/secretos. Exit 2 = Kiro cancela.           │
├─────────────────────────────────────────────────────────────┤
│  Capa 2 — Wrapper de subprocesos (tools/sandboxed_run.sh)  │
│  Envuelve cualquier comando en sandbox-exec. El proceso     │
│  hijo no puede salir del root del proyecto ni llegar a      │
│  internet. PII bloqueada a nivel de syscall.                │
├─────────────────────────────────────────────────────────────┤
│  Capa 1 — Servidor Ollama (config/agent-workspace-sandbox.sb│
│  local_llm.sh y dev_agent.sh corren Ollama dentro de       │
│  sandbox-exec. El modelo no puede leer archivos del repo   │
│  ni acceder a red fuera de 127.0.0.1.                       │
└─────────────────────────────────────────────────────────────┘
```

**Archivos clave:**

| Archivo | Rol |
|---------|-----|
| `config/ollama-sandbox.sb` | Sandbox del Modo A (postulador). Sin acceso al repo. |
| `config/agent-workspace-sandbox.sb` | Sandbox del Modo B y subprocesos. Acceso al repo, sin PII, sin internet. |
| `tools/sandboxed_run.sh` | Wrapper para correr cualquier comando confinado. |
| `.kiro/hooks/workspace-boundary.sh` | Hook que intercepta herramientas de Kiro. |
| `.kiro/hooks/workspace-boundary.kiro.hook` | Configuración del hook (qué herramientas intercepta). |

**Qué está siempre bloqueado (en las tres capas):**

- `profile/master_profile.yaml`
- `job_search.db` + `-shm` + `-wal`
- `.env`
- `backups/`
- `documents/applications/`
- Cualquier path fuera del root del proyecto

---

## Modo A — Postulador (ranking y formularios)

```bash
# Setup (una sola vez)
brew install ollama
tools/local_llm.sh setup     # descarga qwen2.5:7b-instruct (~4.7 GB)
tools/local_llm.sh verify    # cada línea debe decir BLOCKED

# Sesión
tools/local_llm.sh start
eval "$(tools/local_llm.sh env)"
python tools/pipeline.py run --dry-run   # previsualizá el costo antes
python tools/pipeline.py run
tools/local_llm.sh stop
```

---

## Modo B — Programador (código y tests)

```bash
# Setup (una sola vez)
tools/dev_agent.sh setup     # descarga qwen2.5-coder:7b (~4.7 GB)

# Sesión
tools/dev_agent.sh start
tools/dev_agent.sh verify    # confirma que el sandbox funciona
eval "$(tools/dev_agent.sh env)"
# trabajar con Kiro, Cursor, Continue, etc.
tools/dev_agent.sh stop
```

Correr comandos confinados:

```bash
tools/sandboxed_run.sh python -m unittest discover -s tests -t .
tools/sandboxed_run.sh python tools/agent_context.py --pretty
tools/sandboxed_run.sh python tools/pipeline.py status
```

---

## Regla de separación

Los dos modos usan el mismo puerto (`11434`). **Nunca activar los dos a la vez.**
Verificar antes de cambiar de modo:

```bash
tools/local_llm.sh status   # debe decir "stopped" antes de iniciar Modo B
tools/dev_agent.sh status   # debe decir "stopped" antes de iniciar Modo A
```

---

## Verificar que el sandbox está funcionando

```bash
# Modo A
tools/local_llm.sh verify

# Modo B
tools/dev_agent.sh verify

# Wrapper de subprocesos (manual)
tools/sandboxed_run.sh cat profile/master_profile.yaml  # debe fallar con "Operation not permitted"
tools/sandboxed_run.sh cat tools/db.py                  # debe funcionar
tools/sandboxed_run.sh ls /Users/tu-usuario/.ssh        # debe fallar
```
