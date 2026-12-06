from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_CORS_ORIGINS: tuple[str, ...] = (
    "https://goodstock.up.railway.app",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
)


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    port: int = Field(default=7860, validation_alias="PORT")
    db_path: Path | None = Field(default=None, validation_alias="GOODSTOCK_DB_PATH")
    contracts_dir: Path | None = Field(default=None, validation_alias="GOODSTOCK_CONTRACTS_DIR")
    cors_origins_raw: str | None = Field(default=None, validation_alias="GOODSTOCK_CORS_ORIGINS")
    public_url: str | None = Field(default=None, validation_alias="GOODSTOCK_PUBLIC_URL")
    enable_shopper_sim: bool = Field(default=True, validation_alias="GOODSTOCK_ENABLE_SHOPPER_SIM")
    live_camera_ttl_ms: int = Field(
        default=60_000,
        validation_alias="GOODSTOCK_LIVE_CAMERA_TTL_MS",
    )
    force_live_camera: bool = Field(default=False, validation_alias="GOODSTOCK_FORCE_LIVE_CAMERA")
    gemini_api_key: str | None = Field(default=None, validation_alias="GEMINI_API_KEY")
    groq_api_key: str | None = Field(default=None, validation_alias="GROQ_API_KEY")
    log_level: str = Field(default="INFO", validation_alias="GOODSTOCK_LOG_LEVEL")

    @field_validator("live_camera_ttl_ms", mode="before")
    @classmethod
    def _coerce_live_camera_ttl(cls, value: object) -> int:
        if isinstance(value, bool):
            return 60_000
        if isinstance(value, int):
            return max(1_000, value)
        if isinstance(value, str):
            try:
                return max(1_000, int(value.strip()))
            except ValueError:
                return 60_000
        return 60_000

    @field_validator("live_camera_ttl_ms", mode="after")
    @classmethod
    def _clamp_live_camera_ttl(cls, value: int) -> int:
        return max(1_000, value)

    def resolve_db_path(self, override: Path | str | None = None) -> Path:
        if override is not None:
            return Path(override)
        if self.db_path is not None:
            return self.db_path
        return Path(__file__).resolve().parents[1] / "goodstock.db"

    def resolve_contracts_dir(self, override: Path | str | None = None) -> Path:
        if override is not None:
            return Path(override)
        if self.contracts_dir is not None:
            return self.contracts_dir
        repo_default = Path(__file__).resolve().parents[2] / "contracts"
        if repo_default.is_dir():
            return repo_default
        container_default = Path("/app/contracts")
        if container_default.is_dir():
            return container_default
        return repo_default

    def resolve_cors_origins(self) -> list[str]:
        if self.cors_origins_raw is not None:
            parsed = [
                item.strip().rstrip("/")
                for item in self.cors_origins_raw.split(",")
                if item.strip()
            ]
            if parsed:
                return parsed
        origins = list(DEFAULT_CORS_ORIGINS)
        if self.public_url:
            normalized = self.public_url.strip().rstrip("/")
            if normalized and normalized not in origins:
                origins.append(normalized)
        return origins
