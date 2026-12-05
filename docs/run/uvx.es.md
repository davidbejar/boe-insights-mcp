# Ejecutar con uvx

`uvx` ejecuta un programa de Python sin instalarlo en el sistema. La primera vez lo descarga a un entorno privado con caché y después reutiliza ese entorno. Es la forma más rápida de ejecutar `boe-insights-mcp`.

## Qué necesitas

- [uv](https://docs.astral.sh/uv/), que proporciona el comando `uvx`. Compruébalo con `uvx --version`.
- Python 3.11 o superior. uv encuentra uno en tu equipo o descarga uno por ti.
- No hace falta clave de API. La API de datos abiertos del BOE es pública.

## Ejecutarlo

```bash
uvx boe-insights-mcp
```

El servidor habla MCP por entrada y salida estándar (el transporte "stdio"). Eso significa que arranca y se queda esperando en silencio a que un cliente se comunique con él. Es normal ver una línea de arranque y ningún indicador de comandos. Pulsa Ctrl+C para detenerlo.

Normalmente no lo ejecutas a mano. Pones el mismo comando en la configuración de tu cliente MCP y es el cliente quien arranca el servidor. Consulta [Claude Code](clients/claude-code.md), [Claude Desktop](clients/claude-desktop.md), [Cursor](clients/cursor.md), [VS Code](clients/vscode.md) o [cualquier otro cliente](clients/generic.md).

Para ver las opciones:

```bash
uvx boe-insights-mcp --help
```

## Ejecutar el código del repositorio

Para probar el código más reciente que aún no se ha publicado en una versión, ejecútalo directamente desde GitHub:

```bash
uvx --from git+https://github.com/davidbejar/boe-insights-mcp boe-insights-mcp
```

En la configuración de un cliente, usa `"command": "uvx"` con estos argumentos:

```json
["--from", "git+https://github.com/davidbejar/boe-insights-mcp", "boe-insights-mcp"]
```

## Fijar una versión

Puedes pedir una versión exacta, para que un cliente no se encuentre con una nueva por sorpresa:

```bash
uvx boe-insights-mcp@0.2.1
```

## Ajustes

Los ajustes son variables de entorno que empiezan por `BOE_INSIGHTS_`. Todas son opcionales. Defínelas en el shell o en el bloque `env` de la configuración de tu cliente.

```bash
BOE_INSIGHTS_DATA_DIR=$HOME/boe-data uvx boe-insights-mcp
```

| Variable | Valor por defecto | Significado |
|---|---|---|
| `BOE_INSIGHTS_CACHE` | `disk` | `disk` conserva la caché de respuestas entre ejecuciones. `memory` la conserva solo mientras el servidor está en marcha. |
| `BOE_INSIGHTS_CACHE_DIR` | la carpeta de caché de tu plataforma | Dónde se guarda la caché en disco. Se puede borrar sin riesgo. |
| `BOE_INSIGHTS_DATA_DIR` | la carpeta de datos de usuario de tu plataforma | Dónde se guardan las búsquedas guardadas (`saved_searches.sqlite3`). No se debe borrar: contiene tus datos. |
| `BOE_INSIGHTS_STORE` | sin definir | `on` u `off` para el [almacén local opcional](#opcional-el-almacén-local). Si está definida, manda sobre la elección que recuerda la herramienta `store_settings`; si no, se aplica la elección recordada y, a falta de ella, el almacén está activado cuando el extra `duckdb` está instalado. |
| `BOE_INSIGHTS_STORE_DIR` | una carpeta `boe-insights-mcp-store` dentro de la carpeta de datos de usuario de tu plataforma | Dónde está el archivo del almacén (`store.duckdb`). Se puede borrar sin riesgo. Indica una ruta completa: `~` no se expande. |
| `BOE_INSIGHTS_MIN_INTERVAL` | `1.0` | Segundos mínimos entre peticiones a boe.es. |
| `BOE_INSIGHTS_MAX_CONCURRENCY` | `2` | Máximo de peticiones simultáneas a boe.es. |

Las variables sin definir o vacías conservan su valor por defecto. Un valor no válido detiene el servidor al arrancar con un mensaje que nombra la variable.

Con `BOE_INSIGHTS_CACHE=memory` y sin `BOE_INSIGHTS_DATA_DIR`, las búsquedas guardadas también se guardan en memoria y se pierden al detener el servidor.

Los ajustes de HTTP se describen en [Ejecutar por HTTP](http.md). Por stdio no tienen efecto, pero se comprueban igualmente: un valor no válido, un inicio de sesión con GitHub configurado a medias o una lista de acceso sin inicio de sesión con GitHub detienen el servidor al arrancar.

## Opcional: el almacén local

El servidor puede guardar los datos que descarga en un archivo local de DuckDB entre sesiones, de modo que `most_amended_laws` y `explore_amendment_chain` necesiten menos llamadas repetidas y los días pasados del diario oficial no se pidan dos veces al BOE. Para ello hace falta el extra opcional `duckdb`:

```bash
uvx --from "boe-insights-mcp[duckdb]" boe-insights-mcp
```

En la configuración de un cliente, usa `"command": "uvx"` y estos argumentos:

```json
["--from", "boe-insights-mcp[duckdb]", "boe-insights-mcp"]
```

Con el extra instalado, el almacén está activado por defecto. Desactívalo con `BOE_INSIGHTS_STORE=off` o pide al asistente que use la herramienta `store_settings`. Sin el extra no cambia nada. Qué guarda el almacén, cuán actual es y cómo inspeccionarlo o restablecerlo: [El almacén local opcional](../operating.md#el-almacén-local-opcional).

## Véase también

- [Ejecutar desde el código fuente](from-source.md), si quieres modificar el código.
- [Ejecutar por HTTP](http.md), para dar servicio a más de un cliente.
