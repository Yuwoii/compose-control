"""The real program in a subprocess, against clients without a token."""

import http.client
import os
import socket
import subprocess
import sys
import time

import pytest
from conftest import AUTH, TOKEN

HEAD = b"POST /api/services/web/stop HTTP/1.1\r\nHost: x\r\n"
CHUNKED = b"POST /healthz HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
GET = b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n"
LAST_GET = b"GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
FLOOD = 8 * 1024 * 1024  # far above the 64 KiB limit plus all socket buffers


def request(port, path, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        connection.request("GET", path, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    directory = tmp_path_factory.mktemp("server")
    (directory / "services.yaml").write_text("- {name: web, kind: docker, ref: web}\n")
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    env = {
        "PATH": os.environ["PATH"],
        "CONTROL_API_TOKEN": TOKEN,
        "SERVICES_FILE": str(directory / "services.yaml"),
        "BIND_PORT": str(port),
        "DOCKER_HOST": f"unix://{directory}/no-docker.sock",
    }
    process = subprocess.Popen([sys.executable, "-m", "compose_control"], env=env)
    try:
        deadline = time.monotonic() + 45
        while True:
            try:
                assert request(port, "/healthz")[0] == 200
                break
            except OSError:
                assert process.poll() is None, "the server exited"
                assert time.monotonic() < deadline, "the server did not start"
                time.sleep(0.1)
        yield port, process.pid
    finally:
        process.terminate()
        process.wait(20)


@pytest.fixture
def port(server):
    return server[0]


def cpu_seconds(pid):
    with open(f"/proc/{pid}/stat") as file:
        fields = file.read().rpartition(")")[2].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


@pytest.mark.parametrize(
    ("head", "line"),
    [
        pytest.param(HEAD, b"a:b\r\n", id="tiny headers"),
        pytest.param(HEAD, b"X-A: " + b"a" * 65000 + b"\r\n", id="big headers"),
        pytest.param(HEAD, b"a", id="one endless line"),
        pytest.param(CHUNKED + b"0\r\n", b"a:b\r\n", id="trailers"),
        pytest.param(CHUNKED, b"1\r\nx\r\n", id="body after the response"),
        pytest.param(b"", GET, id="pipelined requests"),
    ],
)
def test_endless_input_is_cut_off(port, head, line):
    chunk = line * (65536 // len(line) + 1)
    sent = 0
    with socket.create_connection(("127.0.0.1", port), timeout=20) as connection, pytest.raises(ConnectionError):
        connection.sendall(head)
        while sent < FLOOD:
            connection.sendall(chunk)
            sent += len(chunk)
    assert request(port, "/healthz")[0] == 200


def test_tiny_chunks_cost_little_cpu_time(server):
    # CPU time and not latency, so a busy machine does not matter much.
    port, pid = server
    before = cpu_seconds(pid)
    with socket.create_connection(("127.0.0.1", port), timeout=50) as connection:
        try:
            connection.sendall(CHUNKED + b"1\r\nx\r\n" * 180_000 + b"0\r\n\r\n" + LAST_GET)
            while connection.recv(65536):  # until everything is parsed ...
                pass
        except ConnectionError:  # ... or the server has cut us off
            pass
    assert request(port, "/healthz")[0] == 200
    assert cpu_seconds(pid) - before < 2


def test_a_small_unread_body_keeps_the_connection(port):
    with socket.create_connection(("127.0.0.1", port), timeout=20) as connection:
        connection.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n")
        assert connection.recv(65536).startswith(b"HTTP/1.1 200 ")
        connection.sendall(b"x" * 1000 + LAST_GET)
        answer = b""
        while data := connection.recv(65536):
            answer += data
    assert b"HTTP/1.1 200 " in answer


def test_a_few_pipelined_requests_are_answered(port):
    with socket.create_connection(("127.0.0.1", port), timeout=20) as connection:
        connection.sendall(GET * 10 + LAST_GET)
        answer = b""
        while data := connection.recv(65536):
            answer += data
    assert answer.count(b"HTTP/1.1 200 ") == 11


def test_a_long_cookie_is_accepted(port):
    assert request(port, "/api/services", {**AUTH, "Cookie": "c=" + "x" * 16000})[0] == 200


def test_runs_without_docker(port):
    assert request(port, "/api/services")[0] == 401
    status, body = request(port, "/api/services", AUTH)
    assert status == 200
    assert b'"state":"unknown"' in body and b"docker: cannot reach the API" in body
