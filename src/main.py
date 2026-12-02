import os

import uvicorn


def main() -> None:
    port = int(os.environ.get("PORT", "7860"))
    uvicorn.run(
        "src.api.http_app:create_app",
        factory=True,
        host="0.0.0.0",
        port=port,
        workers=1,
    )


if __name__ == "__main__":
    main()
