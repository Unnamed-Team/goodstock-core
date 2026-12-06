import uvicorn

from src.config import AppSettings
from src.logging_config import configure_logging


def main() -> None:
    settings = AppSettings()
    configure_logging(settings.log_level)
    uvicorn.run(
        "src.api.http_app:create_app",
        factory=True,
        host="0.0.0.0",
        port=settings.port,
        workers=1,
    )


if __name__ == "__main__":
    main()
