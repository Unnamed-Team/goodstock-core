# goodstock-core

Backend de **GoodStock**. Provee la capa de servicios y conciliación en tiempo real que alimenta al **panel operativo de GoodStock** y se integra con los canales de venta de cualquier comercio cliente, resolviendo la brecha entre el stock registrado en el ERP/POS y lo que realmente ocurre en la sala:

- **Catálogo e inventario unificados:** centraliza productos, ubicaciones y disponibilidad real como una capa ágil conectable sobre el sistema de gestión que ya utiliza la tienda.
- **Detección temprana de descalces:** cruza ventas, eventos de sala y telemetría en vivo para identificar stock fantasma, quiebres inminentes y productos fuera de lugar antes de perder ventas.
- **Valorización y priorización operativa:** estima el impacto comercial del riesgo de quiebre y genera alertas y colas de reposición priorizadas directamente para el panel operativo.
- **API de disponibilidad y rescate de ventas:** expone en tiempo real el stock disponible y sugiere sustitutos equivalentes cuando un producto se agota, lista para integrarse en el e-commerce de cualquier tienda cliente *(ejemplificada mediante la tienda demostrativa Cuadra en `goodstock-web`)*.

## Servidor MCP (Model Context Protocol)

`goodstock-core` expone un **servidor MCP oficial** (implementado sobre el SDK Python `mcp` con transporte **Streamable HTTP** en modo *stateless* sobre `/mcp`) para que cualquier agente IA compatible (Claude, Cursor, Antigravity, VS Code o Codex) pueda consultar y operar el inventario real de una tienda de forma aislada y en tiempo real:

- **Aislamiento y autenticación por tienda:** cada workspace dispone de **un único token de acceso** (`gsk_...`) gestionado desde `/api/mcp/token` (exclusivo del rol `Supervisor` activo). En base de datos solo se persiste su **hash SHA-256** junto con el prefijo visible y métricas de uso; cualquier llamada autenticada renueva automáticamente la vigencia del workspace.
- **Autenticación dual:** acepta el header estándar `Authorization: Bearer <token>` *(recomendado)* y enlace directo `/mcp?token=<token>` para clientes que no permiten configurar headers personalizados.
- **Permisos granulares de 3 estados:** la tabla `mcp_workspace_configs` almacena permisos independientes por módulo (`Desactivado`, `Solo lectura` y `Lectura y escritura` en catálogo, inventario, reposiciones, alertas y ajustes; `Desactivado` / `Solo lectura` en métricas y mapa de tienda), además de un control explícito para habilitar o bloquear la eliminación de productos.
- **Filtrado dinámico y sincronización en vivo:** `tools/list` publica únicamente las herramientas permitidas en la configuración vigente del workspace y `tools/call` revalida permisos en cada invocación. Toda escritura ejecutada por un agente IA reutiliza `GoodStockRuntime` y emite frames WebSocket (`CATALOG_UPDATED`, `INVENTORY_UPDATED`, `ALERT_UPDATED`) al instante.
- **Administración REST (Supervisor):** `/api/mcp/config` (`GET`, `PUT`) y `/api/mcp/token` (`POST`, `DELETE`).

## Tecnologías

- **Lenguaje y runtime:** Python 3.12, `uv`
- **API, MCP y tiempo real:** FastAPI, SDK oficial `mcp`, Uvicorn, Pydantic v2, WebSockets, MessagePack, `orjson`
- **Cálculo y datos:** SQLite (modo WAL), NumPy, SciPy
- **Calidad y testing:** Ruff, Mypy (`--strict`), ty, Pytest

## Prerrequisitos

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)

## Inicio rápido

```bash
# 1. Clonar el repositorio e ingresar a la carpeta
git clone https://github.com/Unnamed-Team/goodstock-core.git
cd goodstock-core

# 2. Instalar dependencias del proyecto y herramientas de desarrollo
uv sync --all-groups

# 3. Levantar el servidor API en modo desarrollo (puerto 7860)
uv run uvicorn src.api.http_app:create_app --factory --host 0.0.0.0 --port 7860 --reload

# 4. Ejecutar revisión de estilo, tipado estático y suite de pruebas
uv run ruff check src tests
uv run mypy --strict src
uv run ty check src
uv run pytest
```
