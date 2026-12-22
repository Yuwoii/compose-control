"""Prints the OpenAPI schema: python -m compose_control.openapi > docs/openapi.json"""

import json

from compose_control.api import create_app
from compose_control.orchestrator import ServiceManager


def schema() -> str:
    app = create_app(token="unused", services=ServiceManager([], {}))  # noqa: S106 (this app is never served)
    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    print(schema(), end="")
