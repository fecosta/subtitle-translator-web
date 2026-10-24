"""Entry point for running the web application."""

import uvicorn

from subtitle_translator.config import load_settings


def main() -> None:
    settings = load_settings()
    uvicorn.run(
        "subtitle_translator.web.app:app",
        host=settings.host,
        port=settings.port,
        reload=False,
    )


if __name__ == "__main__":
    main()
