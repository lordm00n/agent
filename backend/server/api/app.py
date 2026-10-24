"""App assembly and entry point."""

import uvicorn

from server.api.routes import create_app


def main() -> None:
    uvicorn.run(create_app(), host="127.0.0.1", port=8000)
