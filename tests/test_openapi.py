import json
from pathlib import Path

from compose_control.openapi import schema

FILE = Path(__file__).parent.parent / "docs/openapi.json"


def test_committed_schema_is_current():
    assert FILE.read_text() == schema(), "run: uv run python -m compose_control.openapi > docs/openapi.json"


def test_schema_content():
    document = json.loads(schema())
    assert document["info"]["version"] == "1"
    ids = set()
    for path, item in document["paths"].items():
        for operation in item.values():
            ids.add(operation["operationId"])
            assert operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"], path
            assert ("security" in operation) == ("401" in operation["responses"]) == (path != "/healthz")
    assert ids == {
        *("healthz", "list_services", "get_service", "restart_service", "start_service", "stop_service"),
        *("get_service_logs", "pause_dns", "resume_dns", "get_dns_stats", "flush_dns_cache", "get_overview"),
    }
    status = document["components"]["schemas"]["ServiceStatus"]
    assert set(status["required"]) == set(status["properties"])
