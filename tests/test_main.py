import subprocess
import sys

import pytest
from conftest import TOKEN

K8S_MESSAGE = (
    "registry.yaml uses kind \"k8s\", but the kubernetes package is not installed: pip install '.[kubernetes]'\n"
)
# Runs the program with an import system that has no kubernetes package, and without starting the server.
RUN = """
import sys
sys.modules["kubernetes"] = None
from compose_control import __main__ as program
program.serve = lambda app, host, port: print("serving on", host, port)
code = program.main()
assert "compose_control.k8s_adapter" not in sys.modules
sys.exit(code)
"""

# The same with a request like that of the power meter client in place of the server.
RUN_REQUEST = """
import httpx
from compose_control import __main__ as program
def serve(app, host, port):
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    httpx.Client(transport=transport).get("http://192.0.2.1/?key=hunter2")
    print("sent")
program.serve = serve
program.main()
"""


@pytest.fixture
def run(tmp_path):
    def run(registry, *command, **env):
        path = tmp_path / "registry.yaml"
        path.write_text(registry)
        env = {"CONTROL_API_TOKEN": TOKEN, "SERVICES_FILE": str(path), **env}
        return subprocess.run(
            [sys.executable, *(command or ("-c", RUN))], env=env, capture_output=True, text=True, timeout=60
        )

    return run


def test_docker_only_never_imports_kubernetes(run):
    result = run("- {name: web, kind: docker, ref: web}", BIND_PORT="1234")
    assert (result.returncode, result.stdout) == (0, "serving on 127.0.0.1 1234\n"), result.stderr


def test_request_urls_are_not_logged(run):
    result = run("- {name: web, kind: docker, ref: web}", "-c", RUN_REQUEST)
    assert (result.stdout, result.stderr) == ("sent\n", "")


def test_k8s_without_the_package(run):
    result = run("- {name: web, kind: docker, ref: web}\n- {name: api, kind: k8s, ref: apps/api}")
    assert (result.returncode, result.stdout, result.stderr) == (2, "", K8S_MESSAGE)


def test_problems_in_both_sources_are_printed_together(run):
    result = run("- {name: web, kind: docker}", "-m", "compose_control", CONTROL_API_TOKEN="hunter2", BIND_PORT="0")
    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.splitlines() == [
        "CONTROL_API_TOKEN: must be at least 32 printable ASCII characters without spaces",
        "BIND_PORT: must be a number from 1 to 65535",
        "registry.yaml: entry 1 (web): ref: is missing",
    ]
