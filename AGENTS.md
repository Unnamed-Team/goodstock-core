# General Guidelines for AI Coding Assistants (API)

This document establishes general coding standards, engineering rules, and contribution workflows for AI coding assistants working on the backend API.

---

## General Development Rules

1. **No Code Comments**:
   - Comments inside code are strictly prohibited unless explicitly requested by the user.
   - Write self-explanatory code using descriptive symbol names, clear structure, and explicit types instead.

2. **No Direct Config File Edits for Dependencies**:
   - Never edit `pyproject.toml` or `uv.lock` manually to install or update packages.
   - Always use `uv` CLI commands (`uv add`, `uv add --dev`, `uv remove`) so versions and lockfiles remain consistent.

3. **Strict Modern Python Typing (Python 3.12+)**:
   - Use built-in generics (`list[T]`, `dict[K, V]`), union syntax (`X | None`), and PEP 695 `type` aliases / generic syntax where appropriate.
   - Explicit parameter and return type annotations are required on all route handlers, service methods, and helper functions (`mypy --strict` and `ty` clean).
   - `typing.Any` is strictly prohibited; use `object`, `Protocol`, `TypedDict`, Pydantic `BaseModel`, or proper generics instead.

4. **Input & Payload Validation**:
   - Every incoming request (body, query parameters, and path parameters) must be validated at the API boundary using Pydantic v2 models (`BaseModel`) and typed FastAPI parameters.

5. **Clean Layering & Error Handling**:
   - Keep HTTP routing/transport concerns strictly separated from business logic and data access.
   - Never leak raw database errors, internal exceptions, or stack traces to clients; map failures to semantic HTTP status codes and structured error responses.
   - Wrap multi-step write operations in atomic transactions whenever data consistency requires it.

6. **No Hardcoded Values or Mock Data**:
   - Hardcoded values, dummy/mock data, and synthetic fallbacks are strictly prohibited in application logic unless explicitly requested by the user.
   - Sample or testing data must live exclusively in database seed scripts or dedicated test fixtures.
   - Endpoints and services must query real data sources, compute real values, or return clean null/empty states.

7. **API Contract Completeness & Layer Order (`DB -> Backend -> OpenAPI -> Frontend`)**:
   - Follow the mandatory layer priority for every change: **1. DB (`storage/`) -> 2. Backend (`domain/`, `engine/`, `api/`) -> 3. OpenAPI (`just sync-contracts`) -> 4. Frontend (`web/`)**.
   - Keep the OpenAPI specification (`contracts/openapi.json` and `web/src/gen/openapi.d.ts`) 100% complete and synchronized with FastAPI at all times.
   - Every endpoint, parameter, request body, response payload, WebSocket schema (`WsEnvelope`, `WsInboundTelemetry`), enum, and error status code must be formally typed and documented without anonymous inline schemas.
   - Run `just sync-contracts` whenever routes or schemas change before touching frontend consumers.

8. **Conventional Commits, Branching & Pull Requests**:
   - All git commit messages must strictly follow the Conventional Commits specification (`feat`, `fix`, `chore`, `refactor`, `test`, `docs`).
   - Commit messages must be concise, single-line only, and omit any extended body description.
   - Every change, new feature, or bug fix must be developed in a dedicated branch (e.g., `feat/<name>`, `fix/<name>`) and submitted via a **Pull Request** for review before being merged into `main`. Direct pushes to `main` are prohibited.

9. **Verification Before Committing**:
   - Before committing or opening a Pull Request, run the full linter, static typecheckers, and test suite across the entire repository (`uv run ruff check src tests`, `uv run mypy --strict src`, `uv run ty check src`, `uv run pytest`) and verify all checks pass.
