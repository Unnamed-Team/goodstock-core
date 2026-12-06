# goodstock-core

Backend de **GoodStock**. Provee la capa de servicios y conciliación en tiempo real que alimenta al **panel operativo de GoodStock** y se integra con los canales de venta de cualquier comercio cliente, resolviendo la brecha entre el stock registrado en el ERP/POS y lo que realmente ocurre en la sala:

- **Catálogo e inventario unificados:** centraliza productos, ubicaciones y disponibilidad real como una capa ágil conectable sobre el sistema de gestión que ya utiliza la tienda.
- **Detección temprana de descalces:** cruza ventas, eventos de sala y telemetría en vivo para identificar stock fantasma, quiebres inminentes y productos fuera de lugar antes de perder ventas.
- **Valorización y priorización operativa:** estima el impacto comercial del riesgo de quiebre y genera alertas y colas de reposición priorizadas directamente para el panel operativo.
- **API de disponibilidad y rescate de ventas:** expone en tiempo real el stock disponible y sugiere sustitutos equivalentes cuando un producto se agota, lista para integrarse en el e-commerce de cualquier tienda cliente *(ejemplificada mediante la tienda demostrativa Cuadra en `goodstock-web`)*.

## Tecnologías

- **Lenguaje y runtime:** Python 3.12, `uv`
- **API y tiempo real:** FastAPI, Uvicorn, Pydantic v2, WebSockets, MessagePack, `orjson`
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
